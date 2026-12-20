import type {
  ExecuteNodeMode,
  MissionPreset,
  ModelProvider,
  ReviewNodeTarget,
  StageId,
  StageModelSelection,
  WorkflowAdvisory,
  WorkflowEdgeDto,
  WorkflowGraphDto,
  WorkflowNodeDto,
  WorkflowNodeKind,
  WorkflowValidationIssue,
  WorkflowValidationResult,
} from "./types";
import { ACTIVE_PROVIDERS, isValidModelId } from "./types";

export const WORKFLOW_GRID_SNAP = 16;
export const MAX_REWORK_ROUNDS = 5;
export const DEFAULT_REWORK_ROUNDS = 2;

const VALID_PROVIDERS = new Set<string>(ACTIVE_PROVIDERS);
const VALID_REASONING = new Set(["off", "low", "medium", "high", "xhigh", "max", "ultra"]);

export interface WorkflowNodeMeta {
  kind: WorkflowNodeKind;
  label: string;
  defaultTitle: string;
}

export const WORKFLOW_NODE_META: readonly WorkflowNodeMeta[] = [
  { kind: "plan", label: "规划", defaultTitle: "需求规划" },
  { kind: "execute", label: "执行", defaultTitle: "任务执行" },
  { kind: "review", label: "审阅", defaultTitle: "质量审阅" },
  { kind: "summarize", label: "汇总", defaultTitle: "意见汇总" },
];

export type WorkflowTemplateId = "blank" | "four_stage" | "single_execute" | "parallel_review" | "competition";

export interface WorkflowTemplateDescriptor {
  id: WorkflowTemplateId;
  label: string;
}

export const WORKFLOW_TEMPLATES: readonly WorkflowTemplateDescriptor[] = [
  { id: "blank", label: "空白画布" },
  { id: "four_stage", label: "默认四阶段协作" },
  { id: "single_execute", label: "单节点快速执行" },
  { id: "competition", label: "双方案竞选 · 手动选一个合并" },
  { id: "parallel_review", label: "双审阅并行汇总" },
];

export function snapToWorkflowGrid(value: number): number {
  if (!Number.isFinite(value)) return 0;
  return Math.max(0, Math.round(value / WORKFLOW_GRID_SNAP) * WORKFLOW_GRID_SNAP);
}

/** Place each DAG layer after all its dependencies, preserving sibling order. */
export function arrangeWorkflow(graph: WorkflowGraphDto): WorkflowGraphDto {
  const placed = new Set<string>();
  const layers: WorkflowNodeDto[][] = [];
  while (placed.size < graph.nodes.length) {
    const layer = graph.nodes.filter(node => !placed.has(node.node_id) &&
      graph.edges.every(edge => edge.target_node_id !== node.node_id || placed.has(edge.source_node_id)));
    if (layer.length === 0) return graph;
    layers.push(layer);
    for (const node of layer) placed.add(node.node_id);
  }

  const height = Math.max(0, ...layers.map(layer => layer.length));
  const positions = new Map<string, WorkflowNodeDto["position"]>();
  layers.forEach((layer, column) => {
    layer.forEach((node, row) => {
      positions.set(node.node_id, { x: 48 + 256 * column, y: 64 + 192 * row + 96 * (height - layer.length) });
    });
  });
  return { ...graph, nodes: graph.nodes.map(node => ({ ...node, position: positions.get(node.node_id)! })) };
}

export function cloneStageModel(sel: StageModelSelection): StageModelSelection {
  return {
    provider: sel.provider,
    native_model: sel.native_model,
    reasoning_level: sel.reasoning_level,
    ...(typeof sel.is_custom === "boolean" ? { is_custom: sel.is_custom } : {}),
  };
}

export const reviewModes = {
  light: { title: "轻量", review: 1, test: 1, total: 2 },
  standard: { title: "标准", review: 2, test: 2, total: 3 },
  strict: { title: "严格", review: 3, test: 2, total: 4 },
};

export function reviewLimitText(graph: WorkflowGraphDto, route: "auto" | "custom" | "preview") {
  const mode = reviewModes[graph.review_mode ?? "standard"];
  const nodes = graph.nodes.filter(n => n.kind === "review");
  const automatic = route !== "custom" || graph.delivery_mode === "auto_merge";
  const rows = nodes.map(n => {
    const enabled = n.auto_rework !== false && (n.rework_target_node_id || (automatic && n.review_target === "candidate_diff"));
    return { title: n.title, count: enabled ? Math.min(n.max_rework_rounds ?? mode.review, mode.review) : 0 };
  });
  const reviews = route === "auto" ? mode.review : Math.min(mode.review, rows.reduce((sum, r) => sum + r.count, 0));
  const tests = automatic && (route === "auto" || graph.nodes.some(n => n.execution_mode === "modify_code" && n.gate_policy !== "defer")) ? mode.test : 0;
  const lower = route === "auto" ? [] : rows.filter(r => r.count < mode.review).map(r => `${r.title}最多 ${r.count} 次`);
  return [`审阅最多打回 ${reviews} 次`, `测试修复最多 ${tests} 次`,
    `全任务最多自动返工 ${Math.min(mode.total, reviews + tests)} 次`, ...lower].join(" · ");
}

export function cloneWorkflowGraph(graph: WorkflowGraphDto): WorkflowGraphDto {
  return {
    format_version: 2,
    ...(graph.delivery_mode ? { delivery_mode: graph.delivery_mode } : {}),
    ...(graph.review_mode ? { review_mode: graph.review_mode } : {}),
    nodes: graph.nodes.map((node) => ({
      ...node,
      model: cloneStageModel(node.model),
      ...(node.selected_source_node_ids ? { selected_source_node_ids: [...node.selected_source_node_ids] } : {}),
      position: { x: node.position.x, y: node.position.y },
    })),
    edges: graph.edges.map((edge) => ({ ...edge })),
  };
}

function templateFields(node_id: string, kind: WorkflowNodeKind, title: string, model: StageModelSelection) {
  return { node_id, kind, title, model: cloneStageModel(model), instructions: "" };
}

/**
 * Deterministic v1 -> v2 linear template mapping preserving all 4 models and reasoning levels.
 */
export function stageModelsToWorkflowGraph(
  stageModels: Record<StageId, StageModelSelection>,
): WorkflowGraphDto {
  return {
    format_version: 2,
    nodes: [
      {
        ...templateFields("node_plan", "plan", "需求规划", stageModels.plan),
        position: { x: 16, y: 128 },
      },
      {
        ...templateFields("node_plan_review", "review", "方案审阅", stageModels.plan_review),
        review_target: "plan",
        rework_target_node_id: "node_plan",
        max_rework_rounds: DEFAULT_REWORK_ROUNDS,
        position: { x: 224, y: 128 },
      },
      {
        ...templateFields("node_implement", "execute", "实现与门禁", stageModels.implement),
        execution_mode: "modify_code",
        position: { x: 432, y: 128 },
      },
      {
        ...templateFields("node_code_review", "review", "核验与合并", stageModels.code_review),
        review_target: "candidate_diff",
        position: { x: 640, y: 128 },
      },
    ],
    edges: [
      { edge_id: "edge_1", source_node_id: "node_plan", target_node_id: "node_plan_review" },
      { edge_id: "edge_2", source_node_id: "node_plan_review", target_node_id: "node_implement" },
      { edge_id: "edge_3", source_node_id: "node_implement", target_node_id: "node_code_review" },
    ],
  };
}

export function resolvePresetWorkflow(preset: MissionPreset): WorkflowGraphDto {
  if (preset.workflow && preset.workflow.format_version === 2) {
    return cloneWorkflowGraph(preset.workflow);
  }
  return stageModelsToWorkflowGraph(preset.stage_models);
}

/**
 * Syncs backward-compatible 4-stage model slots from a v2 workflow graph.
 */
export function deriveStageModelsFromWorkflow(
  graph: WorkflowGraphDto,
  fallback: Record<StageId, StageModelSelection>,
): Record<StageId, StageModelSelection> {
  const plans = graph.nodes.filter((n) => n.kind === "plan");
  const reviews = graph.nodes.filter((n) => n.kind === "review");
  const executes = graph.nodes.filter((n) => n.kind === "execute");

  const planReviewNode =
    reviews.find((n) => n.node_id === "node_plan_review" || n.review_target === "plan") ?? reviews[0];
  const codeReviewNode =
    reviews.find((n) => n.node_id === "node_code_review" || n.review_target === "candidate_diff") ??
    (reviews.length > 1 ? reviews[reviews.length - 1] : reviews[0]);

  return {
    plan: plans[0] ? cloneStageModel(plans[0].model) : cloneStageModel(fallback.plan),
    plan_review: planReviewNode ? cloneStageModel(planReviewNode.model) : cloneStageModel(fallback.plan_review),
    implement: executes[0] ? cloneStageModel(executes[0].model) : cloneStageModel(fallback.implement),
    code_review: codeReviewNode ? cloneStageModel(codeReviewNode.model) : cloneStageModel(fallback.code_review),
  };
}

const variantBranches = ["variant_a", "variant_b"] as const;
const competitionLinks = [
  ["node_plan", "node_plan_review"],
  ...variantBranches.flatMap(id => [["node_plan_review", id], [id, id + "_review"]]),
];

export function createWorkflowFromTemplate(
  templateId: WorkflowTemplateId,
  stageModels: Record<StageId, StageModelSelection>,
): WorkflowGraphDto {
  if (templateId === "blank") {
    return { format_version: 2, nodes: [], edges: [] };
  }
  if (templateId === "single_execute") {
    return {
      format_version: 2,
      nodes: [
        {
          ...templateFields("node_exec_1", "execute", "快速执行", stageModels.implement),
          execution_mode: "modify_code",
          position: { x: 160, y: 128 },
        },
      ],
      edges: [],
    };
  }
  if (templateId === "competition") {
    const [plan, review, writer, final] = stageModelsToWorkflowGraph(stageModels).nodes;
    plan.instructions = "围绕同一需求给出两种有明显区别的实现方向 A、B，共用一套验收条件。";
    const nodes = [plan, review];
    variantBranches.forEach((id, i) => {
      const label = i === 0 ? "A" : "B";
      const y = i === 0 ? 32 : 224;
      nodes.push({
        ...writer, model: cloneStageModel(writer.model), node_id: id, title: "方案 " + label,
        instructions: "仅实现规划中的方案 " + label + "，覆盖全部共同验收条件，使用项目统一的测试方式和入口。",
        position: { x: 432, y },
      }, {
        ...final, model: cloneStageModel(final.model), node_id: id + "_review",
        title: "终审 " + label, position: { x: 640, y },
      });
    });
    return {
      format_version: 2, delivery_mode: "competition", nodes,
      edges: competitionLinks.map(([source_node_id, target_node_id], i) =>
        ({ edge_id: "edge_" + i, source_node_id, target_node_id })),
    };
  }
  if (templateId === "parallel_review") {
    return {
      format_version: 2,
      nodes: [
        {
          ...templateFields("node_plan_1", "plan", "规划", stageModels.plan),
          position: { x: 16, y: 144 },
        },
        {
          ...templateFields("node_review_arch", "review", "审阅 · 实现可行性", stageModels.plan_review),
          instructions: "检查架构边界与实现可行性",
          review_target: "plan",
          position: { x: 224, y: 48 },
        },
        {
          ...templateFields("node_review_test", "review", "审阅 · 测试覆盖", stageModels.code_review),
          instructions: "检查边界条件与回归测试覆盖",
          review_target: "plan",
          position: { x: 224, y: 240 },
        },
        {
          ...templateFields("node_summarize_1", "summarize", "汇总两份意见", stageModels.plan),
          instructions: "综合两份审阅结论，给出可执行指令",
          position: { x: 432, y: 144 },
        },
        {
          ...templateFields("node_exec_1", "execute", "执行", stageModels.implement),
          execution_mode: "modify_code",
          position: { x: 640, y: 144 },
        },
      ],
      edges: [
        { edge_id: "edge_p_r1", source_node_id: "node_plan_1", target_node_id: "node_review_arch" },
        { edge_id: "edge_p_r2", source_node_id: "node_plan_1", target_node_id: "node_review_test" },
        { edge_id: "edge_r1_sum", source_node_id: "node_review_arch", target_node_id: "node_summarize_1" },
        { edge_id: "edge_r2_sum", source_node_id: "node_review_test", target_node_id: "node_summarize_1" },
        { edge_id: "edge_sum_exec", source_node_id: "node_summarize_1", target_node_id: "node_exec_1" },
      ],
    };
  }
  return stageModelsToWorkflowGraph(stageModels);
}

export function createWorkflowNode(
  kind: WorkflowNodeKind,
  existingNodes: WorkflowNodeDto[],
  stageModels: Record<StageId, StageModelSelection>,
  position?: { x: number; y: number },
): WorkflowNodeDto {
  const existingIds = new Set(existingNodes.map((n) => n.node_id));
  let seq = existingNodes.filter((n) => n.kind === kind).length + 1;
  let nodeId = `node_${kind}_${seq}`;
  while (existingIds.has(nodeId)) {
    seq += 1;
    nodeId = `node_${kind}_${seq}`;
  }

  const meta = WORKFLOW_NODE_META.find((m) => m.kind === kind) ?? WORKFLOW_NODE_META[0];
  const defaultModel =
    kind === "plan"
      ? stageModels.plan
      : kind === "review"
        ? stageModels.plan_review
        : kind === "execute"
          ? stageModels.implement
          : stageModels.plan;

  const fallbackPos = {
    x: snapToWorkflowGrid(64 + (existingNodes.length % 4) * 256),
    y: snapToWorkflowGrid(80 + Math.floor(existingNodes.length / 4) * 160),
  };

  return {
    node_id: nodeId,
    kind,
    title: seq > 1 ? `${meta.defaultTitle} ${seq}` : meta.defaultTitle,
    model: cloneStageModel(defaultModel),
    instructions: "",
    ...(kind === "execute" ? { execution_mode: "modify_code" as ExecuteNodeMode } : {}),
    ...(kind === "review" ? { review_target: "auto" as ReviewNodeTarget } : {}),
    position: position
      ? { x: snapToWorkflowGrid(position.x), y: snapToWorkflowGrid(position.y) }
      : fallbackPos,
  };
}

export function createWorkflowEdgeId(existingEdges: WorkflowEdgeDto[]): string {
  const ids = new Set(existingEdges.map((e) => e.edge_id));
  let seq = existingEdges.length + 1;
  let edgeId = `edge_${seq}`;
  while (ids.has(edgeId)) {
    seq += 1;
    edgeId = `edge_${seq}`;
  }
  return edgeId;
}

/**
 * Checks whether a workflow graph is the standard linear 4-stage topology.
 */
export function isStandardFourStageGraph(graph: WorkflowGraphDto): boolean {
  if (graph.nodes.length !== 4 || graph.edges.length !== 3) return false;
  const ids = graph.nodes.map((n) => n.node_id);
  if (
    ids[0] !== "node_plan" ||
    ids[1] !== "node_plan_review" ||
    ids[2] !== "node_implement" ||
    ids[3] !== "node_code_review"
  ) {
    return false;
  }
  const edgeSet = new Set(graph.edges.map((e) => `${e.source_node_id}->${e.target_node_id}`));
  return (
    edgeSet.has("node_plan->node_plan_review") &&
    edgeSet.has("node_plan_review->node_implement") &&
    edgeSet.has("node_implement->node_code_review")
  );
}

export function workflowReadiness(validation: WorkflowValidationResult): { runnable: boolean; reason: string | null } {
  if (!validation.runnable) {
    const firstIssue = validation.issues[0];
    return {
      runnable: false,
      reason: firstIssue?.message ?? "当前工作流不可运行，请先检查节点与连线。",
    };
  }
  return { runnable: true, reason: null };
}

export function getTerminalWorkflowNodes(graph: WorkflowGraphDto): WorkflowNodeDto[] {
  const sources = new Set(graph.edges.map((e) => e.source_node_id));
  return graph.nodes.filter((node) => !sources.has(node.node_id));
}

const STAGE_TO_NODE_ID: Record<StageId, string> = {
  plan: "node_plan",
  plan_review: "node_plan_review",
  implement: "node_implement",
  code_review: "node_code_review",
};

/**
 * Updates ONLY the target stage node's model selection in a standard 4-stage graph,
 * preserving custom node titles, instructions, positions, and execution/review settings.
 */
export function updateStageNodeModelInGraph(
  graph: WorkflowGraphDto,
  stageId: StageId,
  nextSelection: StageModelSelection,
): WorkflowGraphDto {
  const targetNodeId = STAGE_TO_NODE_ID[stageId];
  if (!graph.nodes.some((n) => n.node_id === targetNodeId)) {
    return graph;
  }
  return {
    ...graph,
    nodes: graph.nodes.map((node) =>
      node.node_id === targetNodeId ? { ...node, model: cloneStageModel(nextSelection) } : node,
    ),
  };
}

// Direct parents come first so existing default selections stay stable.
export function upstreamIds(graph: WorkflowGraphDto, id: string): Set<string> {
  const valid = new Set(graph.nodes.map(n => n.node_id));
  const result = new Set<string>();
  const queue = [id];
  for (const target of queue) {
    for (const { source_node_id: source, target_node_id } of graph.edges) {
      if (target_node_id !== target || source === id || !valid.has(source) || result.has(source)) continue;
      result.add(source);
      queue.push(source);
    }
  }
  return result;
}

// Preserve an explicit source or rework target while another path still reaches it.
export function removeFromGraph(graph: WorkflowGraphDto, kind: "node" | "edge", id: string): WorkflowGraphDto {
  const next = {
    ...graph,
    nodes: graph.nodes.filter(n => kind !== "node" || n.node_id !== id),
    edges: graph.edges.filter(e => kind === "edge" ? e.edge_id !== id : e.source_node_id !== id && e.target_node_id !== id),
  };
  next.nodes = next.nodes.map(node => {
    if (!node.selected_source_node_ids && !node.rework_target_node_id) return node;
    const upstream = upstreamIds(next, node.node_id);
    const copy = { ...node };
    if (node.selected_source_node_ids) {
      const selected = node.selected_source_node_ids.filter(source => upstream.has(source));
      copy.selected_source_node_ids = selected.length ? selected : undefined;
      if (!selected.length && copy.candidate_source_policy === "explicit") copy.candidate_source_policy = "auto";
    }
    if (node.rework_target_node_id && !upstream.has(node.rework_target_node_id)) {
      delete copy.rework_target_node_id;
      delete copy.max_rework_rounds;
    }
    return copy;
  });
  return next;
}

/**
 * Validates DAG structure, cycle edges, self-loops, dangling/duplicate edges, and node models.
 * Returns exact offending node_ids and edge_ids so the canvas can highlight them directly.
 */
export function validateWorkflowGraph(graph: WorkflowGraphDto): WorkflowValidationResult {
  const issues: WorkflowValidationIssue[] = [];
  const errorNodeSet = new Set<string>();
  const errorEdgeSet = new Set<string>();

  function addIssue(code: WorkflowValidationIssue["code"], message: string, node_ids: string[] = [], edge_ids: string[] = []) {
    issues.push({ code, message, node_ids, edge_ids });
    // Dangling and duplicate edges give context about endpoints without marking the nodes invalid.
    if (code !== "DANGLING_EDGE" && code !== "DUPLICATE_EDGE") node_ids.forEach(id => errorNodeSet.add(id));
    edge_ids.forEach(id => errorEdgeSet.add(id));
  }
  const nodeMap = new Map<string, WorkflowNodeDto>();

  for (const node of graph.nodes) {
    if (nodeMap.has(node.node_id)) {
      addIssue("DUPLICATE_NODE_ID", `存在重复节点 ID：${node.node_id}`, [node.node_id]);
    } else {
      nodeMap.set(node.node_id, node);
    }

    const title = node.title.trim();
    if (title.length === 0 || title.length > 80) {
      addIssue("INVALID_NODE_TITLE", `节点「${node.node_id}」名称需为 1–80 字`, [node.node_id]);
    }

    if (
      !VALID_PROVIDERS.has(node.model.provider) ||
      !isValidModelId(node.model.native_model) ||
      !VALID_REASONING.has(node.model.reasoning_level)
    ) {
      addIssue("INVALID_NODE_MODEL", `节点「${title || node.node_id}」模型配置不完整`, [node.node_id]);
    }
  }

  const seenEdgePairs = new Map<string, string>();
  const validEdges: WorkflowEdgeDto[] = [];

  for (const edge of graph.edges) {
    if (edge.source_node_id === edge.target_node_id) {
      const nodeTitle = nodeMap.get(edge.source_node_id)?.title || edge.source_node_id;
      addIssue("SELF_LOOP", `节点「${nodeTitle}」不能连接到自身`, [edge.source_node_id], [edge.edge_id]);
      continue;
    }

    if (!nodeMap.has(edge.source_node_id) || !nodeMap.has(edge.target_node_id)) {
      addIssue("DANGLING_EDGE", `连线「${edge.edge_id}」指向了不存在的节点`, [edge.source_node_id, edge.target_node_id].filter((id) => nodeMap.has(id)), [edge.edge_id]);
      continue;
    }

    const pairKey = `${edge.source_node_id}->${edge.target_node_id}`;
    if (seenEdgePairs.has(pairKey)) {
      const srcTitle = nodeMap.get(edge.source_node_id)?.title || edge.source_node_id;
      const dstTitle = nodeMap.get(edge.target_node_id)?.title || edge.target_node_id;
      addIssue("DUPLICATE_EDGE", `存在重复连线：${srcTitle} → ${dstTitle}`, [edge.source_node_id, edge.target_node_id], [seenEdgePairs.get(pairKey)!, edge.edge_id]);
      continue;
    }

    seenEdgePairs.set(pairKey, edge.edge_id);
    validEdges.push(edge);
  }

  for (const node of graph.nodes) {
    if (node.candidate_source_policy !== "explicit" && node.selected_source_node_ids?.length) {
      addIssue("INVALID_CANDIDATE_SOURCE", "指定候选来源前请先选择指定上游模式", [node.node_id]);
    }
    if (node.candidate_source_policy !== "explicit" && !node.rework_target_node_id) continue;
    const upstream = upstreamIds(graph, node.node_id);
    if (node.candidate_source_policy === "explicit") {
      const sel = node.selected_source_node_ids ?? [];
      if (sel.length === 0) {
        addIssue("INVALID_CANDIDATE_SOURCE", `执行节点「${node.title || node.node_id}」选择指定上游候选时，至少需要选定 1 个上游节点`, [node.node_id]);
      }
      for (const sid of sel) {
        if (!upstream.has(sid)) {
          const srcTitle = nodeMap.get(sid)?.title || sid;
          addIssue("INVALID_CANDIDATE_SOURCE", `执行节点「${node.title || node.node_id}」指定的上游「${srcTitle}」不在当前节点的上游`, [node.node_id]);
        }
      }
    }
    if (node.rework_target_node_id) {
      if (node.kind !== "review") {
        addIssue("INVALID_REWORK_TARGET", `仅审阅节点支持配置打回重做目标`, [node.node_id]);
      } else if (!upstream.has(node.rework_target_node_id)) {
        const srcTitle = nodeMap.get(node.rework_target_node_id)?.title || node.rework_target_node_id;
        addIssue("INVALID_REWORK_TARGET", `审阅节点「${node.title || node.node_id}」指定的打回重做目标「${srcTitle}」不在当前节点的上游`, [node.node_id]);
      }
    }
  }

  // Exact cycle detection: find all edges belonging to any directed cycle via reachability check.
  const adjacency = new Map<string, WorkflowEdgeDto[]>();
  for (const node of graph.nodes) {
    adjacency.set(node.node_id, []);
  }
  for (const edge of validEdges) {
    adjacency.get(edge.source_node_id)?.push(edge);
  }

  const canReach = (startId: string, goalId: string): string[] | null => {
    const visited = new Set<string>([startId]);
    const queue: Array<{ id: string; path: string[] }> = [{ id: startId, path: [startId] }];
    while (queue.length > 0) {
      const cur = queue.shift()!;
      for (const outEdge of adjacency.get(cur.id) ?? []) {
        if (outEdge.target_node_id === goalId) {
          return [...cur.path, goalId];
        }
        if (!visited.has(outEdge.target_node_id)) {
          visited.add(outEdge.target_node_id);
          queue.push({ id: outEdge.target_node_id, path: [...cur.path, outEdge.target_node_id] });
        }
      }
    }
    return null;
  };

  const cycleEdgeIds: string[] = [];
  const cycleNodeIds = new Set<string>();
  let sampleCyclePath: string[] | null = null;

  for (const edge of validEdges) {
    const backPath = canReach(edge.target_node_id, edge.source_node_id);
    if (backPath) {
      cycleEdgeIds.push(edge.edge_id);
      cycleNodeIds.add(edge.source_node_id);
      cycleNodeIds.add(edge.target_node_id);
      if (!sampleCyclePath) {
        sampleCyclePath = [edge.source_node_id, ...backPath];
      }
    }
  }

  if (cycleEdgeIds.length > 0) {
    const readablePath = (sampleCyclePath ?? [])
      .map((id) => nodeMap.get(id)?.title || id)
      .join(" → ");
    addIssue("CYCLE", readablePath ? `检测到环路：${readablePath}` : "工作流中存在环路，请断开循环连线",
      Array.from(cycleNodeIds), cycleEdgeIds);
  }

  if (graph.delivery_mode === "competition") {
    const matches = graph.nodes.length === 6 && nodeMap.get("node_plan")?.kind === "plan"
      && nodeMap.get("node_plan_review")?.kind === "review" && nodeMap.get("node_plan_review")?.review_target === "plan"
      && variantBranches.every(id => nodeMap.get(id)?.kind === "execute" && nodeMap.get(id)?.execution_mode === "modify_code"
        && nodeMap.get(id + "_review")?.kind === "review" && nodeMap.get(id + "_review")?.review_target === "candidate_diff")
      && graph.edges.length === competitionLinks.length && competitionLinks.every(([from, to]) =>
        graph.edges.some(e => e.source_node_id === from && e.target_node_id === to));
    if (!matches) addIssue("INVALID_COMPETITION", "双方案需要共用规划和方案审阅，A、B 分别实现并单独终审。请恢复双方案模板。");
  }
  const hasStructuralErrors = issues.length > 0;
  if (graph.nodes.length === 0) {
    addIssue("EMPTY_GRAPH", "空白画布可继续编辑或保存，至少添加一个节点后才能运行");
  }

  return {
    validForSave: !hasStructuralErrors,
    runnable: !hasStructuralErrors && graph.nodes.length > 0,
    issues,
    errorNodeIds: Array.from(errorNodeSet),
    errorEdgeIds: Array.from(errorEdgeSet),
  };
}

/**
 * Non-blocking static advisories for parallel write workflows (1:1 with backend candidate-lineage semantics):
 * - Cross-provider write lineage warning for high-risk independent review invariance
 * - Multiple parallel write candidates feeding directly into a `candidate_diff` review node
 * - Deferred-gate write node with no downstream candidate-inheriting write node that runs gates
 */
export function analyzeWorkflowAdvisories(graph: WorkflowGraphDto): WorkflowAdvisory[] {
  const advisories: WorkflowAdvisory[] = [];
  const nodeById = new Map<string, WorkflowNodeDto>();
  for (const node of graph.nodes) {
    if (!nodeById.has(node.node_id)) {
      nodeById.set(node.node_id, node);
    }
  }

  const parentsById = new Map<string, string[]>();
  for (const node of nodeById.values()) {
    parentsById.set(node.node_id, []);
  }
  const seenPairs = new Set<string>();
  for (const edge of graph.edges) {
    if (edge.source_node_id === edge.target_node_id) continue;
    if (!nodeById.has(edge.source_node_id) || !nodeById.has(edge.target_node_id)) continue;
    const key = `${edge.source_node_id}->${edge.target_node_id}`;
    if (seenPairs.has(key)) continue;
    seenPairs.add(key);
    parentsById.get(edge.target_node_id)!.push(edge.source_node_id);
  }

  const isWriteNode = (node: WorkflowNodeDto | undefined): node is WorkflowNodeDto =>
    Boolean(node && node.kind === "execute" && node.execution_mode === "modify_code");

  // Walk through read-only nodes until reaching the first writer on each path.
  const collectEffectiveWriteNodeIds = (nodeId: string, visited = new Set<string>()): string[] => {
    if (visited.has(nodeId)) return [];
    visited.add(nodeId);
    const node = nodeById.get(nodeId);
    if (!node) return [];
    if (isWriteNode(node)) return [node.node_id];
    const out: string[] = [];
    for (const pid of parentsById.get(nodeId) ?? []) {
      for (const wid of collectEffectiveWriteNodeIds(pid, visited)) {
        if (!out.includes(wid)) out.push(wid);
      }
    }
    return out;
  };

  const upstreamWriteIdsByNode = new Map<string, string[]>();
  const downstreamWriteIdsByNode = new Map<string, string[]>();
  for (const node of nodeById.values()) {
    if (!isWriteNode(node)) continue;
    downstreamWriteIdsByNode.set(node.node_id, []);
  }

  for (const node of nodeById.values()) {
    if (!isWriteNode(node)) continue;
    const policy = node.candidate_source_policy ?? "auto";
    let upstreamWrites: string[] = [];
    if (policy === "base") {
      upstreamWrites = [];
    } else {
      const upstream = upstreamIds(graph, node.node_id);
      const sourceIds =
        policy === "explicit"
          ? (node.selected_source_node_ids ?? []).filter((sid) => upstream.has(sid))
          : (parentsById.get(node.node_id) ?? []);
      const acc: string[] = [];
      for (const sid of sourceIds) {
        for (const wid of collectEffectiveWriteNodeIds(sid)) {
          if (wid !== node.node_id && !acc.includes(wid)) acc.push(wid);
        }
      }
      upstreamWrites = acc;
    }
    upstreamWriteIdsByNode.set(node.node_id, upstreamWrites);
    for (const upId of upstreamWrites) {
      downstreamWriteIdsByNode.get(upId)?.push(node.node_id);
    }
  }

  // Compute cumulative contributing providers per write node (cycle-safe).
  const contributingProvidersMemo = new Map<string, ModelProvider[]>();
  const computeContributingProviders = (writeNodeId: string, stack = new Set<string>()): ModelProvider[] => {
    const cached = contributingProvidersMemo.get(writeNodeId);
    if (cached) return cached;
    if (stack.has(writeNodeId)) return [];
    const node = nodeById.get(writeNodeId);
    if (!isWriteNode(node)) return [];
    stack.add(writeNodeId);
    const providers = new Set<ModelProvider>([node.model.provider]);
    for (const upId of upstreamWriteIdsByNode.get(writeNodeId) ?? []) {
      for (const p of computeContributingProviders(upId, stack)) {
        providers.add(p);
      }
    }
    stack.delete(writeNodeId);
    const list = Array.from(providers).sort();
    contributingProvidersMemo.set(writeNodeId, list);
    return list;
  };

  // Precompute candidate_diff review nodes linked to each effective write node.
  const reviewNodesByEffectiveWriteId = new Map<string, string[]>();
  for (const node of nodeById.values()) {
    if (node.kind !== "review" || node.review_target !== "candidate_diff") continue;
    const effWrites: string[] = [];
    for (const pid of parentsById.get(node.node_id) ?? []) {
      for (const wid of collectEffectiveWriteNodeIds(pid)) {
        if (!effWrites.includes(wid)) effWrites.push(wid);
      }
    }
    if (effWrites.length === 1) {
      const wid = effWrites[0];
      const list = reviewNodesByEffectiveWriteId.get(wid) ?? [];
      list.push(node.node_id);
      reviewNodesByEffectiveWriteId.set(wid, list);
    } else if (effWrites.length > 1) {
      const names = effWrites.map((wid) => nodeById.get(wid)?.title || wid).join("、");
      advisories.push({
        code: "MULTI_CANDIDATE_DIRECT_REVIEW",
        severity: "warning",
        title: `审阅节点「${node.title}」直连了多个并行写分支`,
        message: `审阅节点「${node.title}」直接接收了 ${effWrites.length} 个并行写节点（${names}）。审阅节点不会自动合并多份候选，也不会加载完整 diff；建议在汇合处增加一个「修改代码 + 自动接力上游候选」的联调整合节点，再连接到本审阅节点。`,
        node_ids: [node.node_id, ...effWrites],
      });
    }
  }

  // 1. Cross-provider write lineage advisory (keep high-risk independent review invariant intact).
  for (const node of nodeById.values()) {
    if (!isWriteNode(node)) continue;
    const providers = computeContributingProviders(node.node_id);
    if (providers.length < 2) continue;
    const upWrites = upstreamWriteIdsByNode.get(node.node_id) ?? [];
    // Report at each minimal node that first combines both providers to avoid redundant banners.
    const alreadyMixedUpstream = upWrites.some((upId) => computeContributingProviders(upId).length >= 2);
    if (alreadyMixedUpstream) continue;

    // Collect affected nodes: this node, direct upstream write nodes, and downstream write/review nodes inheriting it.
    const affectedIds: string[] = [node.node_id];
    for (const upId of upWrites) {
      if (!affectedIds.includes(upId)) affectedIds.push(upId);
    }
    const queue = [node.node_id];
    const seenDown = new Set<string>([node.node_id]);
    while (queue.length > 0) {
      const cur = queue.shift()!;
      for (const revId of reviewNodesByEffectiveWriteId.get(cur) ?? []) {
        if (!affectedIds.includes(revId)) affectedIds.push(revId);
      }
      for (const nextW of downstreamWriteIdsByNode.get(cur) ?? []) {
        if (!seenDown.has(nextW)) {
          seenDown.add(nextW);
          queue.push(nextW);
        }
      }
    }

    advisories.push({
      code: "CROSS_PROVIDER_HIGH_RISK_MIX",
      severity: "warning",
      title: `跨 Provider 混写高风险预警（${node.title}）`,
      message: `节点「${node.title}」产出的候选包含多个 Provider 的贡献（${providers.join("、")}）。优先保留未参与编写的 Provider 做独立审阅；如只能同源审阅，须由你确认合并，不能无人值守合并。`,
      node_ids: affectedIds,
    });
  }

  // 2. Deferred-gate write node with no downstream candidate-inheriting write node running gates.
  for (const node of nodeById.values()) {
    if (!isWriteNode(node) || node.gate_policy !== "defer") continue;
    let hasDownstreamGateRunner = false;
    const visited = new Set<string>([node.node_id]);
    const queue = [...(downstreamWriteIdsByNode.get(node.node_id) ?? [])];
    while (queue.length > 0) {
      const curId = queue.shift()!;
      if (visited.has(curId)) continue;
      visited.add(curId);
      const curNode = nodeById.get(curId);
      if (isWriteNode(curNode) && (curNode.gate_policy ?? "run") !== "defer") {
        hasDownstreamGateRunner = true;
        break;
      }
      for (const nextId of downstreamWriteIdsByNode.get(curId) ?? []) {
        if (!visited.has(nextId)) queue.push(nextId);
      }
    }
    if (!hasDownstreamGateRunner) {
      advisories.push({
        code: "DEFERRED_GATE_WITHOUT_DOWNSTREAM_GATE_NODE",
        severity: "warning",
        title: `「${node.title}」暂缓了门禁但下游缺少校验节点`,
        message: `写节点「${node.title}」设置了暂缓全局门禁，但下游没有接力该候选并执行门禁的整合写节点。合并前仍强制要求通过全部 L2 门禁，届时需在运行视图中手动补跑门禁后才可审阅与合并。`,
        node_ids: [node.node_id],
      });
    }
  }

  return advisories;
}
