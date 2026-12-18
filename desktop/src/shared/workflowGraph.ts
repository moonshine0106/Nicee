import type {
  CandidateSourcePolicy,
  ExecuteNodeMode,
  GatePolicy,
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

export const WORKFLOW_NODE_ID_RE = /^[A-Za-z0-9._-]{1,64}$/;
export const WORKFLOW_EDGE_ID_RE = /^[A-Za-z0-9._-]{1,64}$/;
export const WORKFLOW_GRID_SNAP = 16;
export const MAX_WORKFLOW_NODES = 32;
export const MAX_WORKFLOW_EDGES = 96;
export const MAX_REWORK_ROUNDS = 5;
export const DEFAULT_REWORK_ROUNDS = 2;

const VALID_PROVIDERS = new Set<string>(ACTIVE_PROVIDERS);
const VALID_REASONING = new Set(["off", "low", "medium", "high", "xhigh", "max", "ultra"]);
const VALID_NODE_KINDS = new Set<WorkflowNodeKind>(["plan", "execute", "review", "summarize"]);
const VALID_EXECUTION_MODES = new Set<ExecuteNodeMode>(["answer", "modify_code"]);
const VALID_REVIEW_TARGETS = new Set<ReviewNodeTarget>(["auto", "plan", "candidate_diff", "review_feedback"]);
const VALID_CANDIDATE_SOURCE_POLICIES = new Set<CandidateSourcePolicy>(["auto", "base", "explicit"]);
const VALID_GATE_POLICIES = new Set<GatePolicy>(["run", "defer"]);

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
        node_id: "node_plan",
        kind: "plan",
        title: "需求规划",
        model: cloneStageModel(stageModels.plan),
        instructions: "",
        position: { x: 16, y: 128 },
      },
      {
        node_id: "node_plan_review",
        kind: "review",
        title: "方案审阅",
        model: cloneStageModel(stageModels.plan_review),
        instructions: "",
        review_target: "plan",
        rework_target_node_id: "node_plan",
        max_rework_rounds: DEFAULT_REWORK_ROUNDS,
        position: { x: 224, y: 128 },
      },
      {
        node_id: "node_implement",
        kind: "execute",
        title: "实现与门禁",
        model: cloneStageModel(stageModels.implement),
        instructions: "",
        execution_mode: "modify_code",
        position: { x: 432, y: 128 },
      },
      {
        node_id: "node_code_review",
        kind: "review",
        title: "核验与合并",
        model: cloneStageModel(stageModels.code_review),
        instructions: "",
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
          node_id: "node_exec_1",
          kind: "execute",
          title: "快速执行",
          model: cloneStageModel(stageModels.implement),
          instructions: "",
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
          node_id: "node_plan_1",
          kind: "plan",
          title: "规划",
          model: cloneStageModel(stageModels.plan),
          instructions: "",
          position: { x: 16, y: 144 },
        },
        {
          node_id: "node_review_arch",
          kind: "review",
          title: "审阅 · 实现可行性",
          model: cloneStageModel(stageModels.plan_review),
          instructions: "检查架构边界与实现可行性",
          review_target: "plan",
          position: { x: 224, y: 48 },
        },
        {
          node_id: "node_review_test",
          kind: "review",
          title: "审阅 · 测试覆盖",
          model: cloneStageModel(stageModels.code_review),
          instructions: "检查边界条件与回归测试覆盖",
          review_target: "plan",
          position: { x: 224, y: 240 },
        },
        {
          node_id: "node_summarize_1",
          kind: "summarize",
          title: "汇总两份意见",
          model: cloneStageModel(stageModels.plan),
          instructions: "综合两份审阅结论，给出可执行指令",
          position: { x: 432, y: 144 },
        },
        {
          node_id: "node_exec_1",
          kind: "execute",
          title: "执行",
          model: cloneStageModel(stageModels.implement),
          instructions: "",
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

export function hasModifyCodeExecuteNode(graph: WorkflowGraphDto): boolean {
  return graph.nodes.some((node) => node.kind === "execute" && node.execution_mode === "modify_code");
}

export function isWorkflowRunnable(graph: WorkflowGraphDto): { runnable: boolean; reason: string | null } {
  const validation = validateWorkflowGraph(graph);
  if (!validation.runnable) {
    const firstIssue = validation.issues[0];
    return {
      runnable: false,
      reason: firstIssue?.message ?? "当前工作流不可运行，请先检查节点与连线。",
    };
  }
  return { runnable: true, reason: null };
}

export function isPhaseBRunnable(graph: WorkflowGraphDto): { runnable: boolean; reason: string | null } {
  return isWorkflowRunnable(graph);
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
 * Verifies that for standard 4-stage workflows, the legacy `stage_models` slots
 * match the authoritative workflow nodes exactly (no split-brain launch parameters).
 */
export function hasConflictingStageModels(
  graph: WorkflowGraphDto,
  stageModels: Record<StageId, StageModelSelection>,
): boolean {
  if (!isStandardFourStageGraph(graph)) {
    return false;
  }
  const byId = new Map(graph.nodes.map((n) => [n.node_id, n]));
  for (const stageId of Object.keys(STAGE_TO_NODE_ID) as StageId[]) {
    const node = byId.get(STAGE_TO_NODE_ID[stageId]);
    const slot = stageModels[stageId];
    if (!node || !slot) return true;
    if (
      node.model.provider !== slot.provider ||
      node.model.native_model !== slot.native_model ||
      node.model.reasoning_level !== slot.reasoning_level
    ) {
      return true;
    }
  }
  return false;
}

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

/**
 * Validates DAG structure, cycle edges, self-loops, dangling/duplicate edges, and node models.
 * Returns exact offending node_ids and edge_ids so the canvas can highlight them directly.
 */
export function validateWorkflowGraph(graph: WorkflowGraphDto): WorkflowValidationResult {
  const issues: WorkflowValidationIssue[] = [];
  const errorNodeSet = new Set<string>();
  const errorEdgeSet = new Set<string>();

  const nodeMap = new Map<string, WorkflowNodeDto>();

  for (const node of graph.nodes) {
    if (nodeMap.has(node.node_id)) {
      issues.push({
        code: "DUPLICATE_NODE_ID",
        message: `存在重复节点 ID：${node.node_id}`,
        node_ids: [node.node_id],
        edge_ids: [],
      });
      errorNodeSet.add(node.node_id);
    } else {
      nodeMap.set(node.node_id, node);
    }

    const title = node.title.trim();
    if (title.length === 0 || title.length > 80) {
      issues.push({
        code: "INVALID_NODE_TITLE",
        message: `节点「${node.node_id}」名称需为 1–80 字`,
        node_ids: [node.node_id],
        edge_ids: [],
      });
      errorNodeSet.add(node.node_id);
    }

    if (
      !VALID_PROVIDERS.has(node.model.provider) ||
      !isValidModelId(node.model.native_model) ||
      !VALID_REASONING.has(node.model.reasoning_level)
    ) {
      issues.push({
        code: "INVALID_NODE_MODEL",
        message: `节点「${title || node.node_id}」模型配置不完整`,
        node_ids: [node.node_id],
        edge_ids: [],
      });
      errorNodeSet.add(node.node_id);
    }
  }

  const seenEdgePairs = new Map<string, string>();
  const validEdges: WorkflowEdgeDto[] = [];

  for (const edge of graph.edges) {
    if (edge.source_node_id === edge.target_node_id) {
      const nodeTitle = nodeMap.get(edge.source_node_id)?.title || edge.source_node_id;
      issues.push({
        code: "SELF_LOOP",
        message: `节点「${nodeTitle}」不能连接到自身`,
        node_ids: [edge.source_node_id],
        edge_ids: [edge.edge_id],
      });
      errorNodeSet.add(edge.source_node_id);
      errorEdgeSet.add(edge.edge_id);
      continue;
    }

    if (!nodeMap.has(edge.source_node_id) || !nodeMap.has(edge.target_node_id)) {
      issues.push({
        code: "DANGLING_EDGE",
        message: `连线「${edge.edge_id}」指向了不存在的节点`,
        node_ids: [edge.source_node_id, edge.target_node_id].filter((id) => nodeMap.has(id)),
        edge_ids: [edge.edge_id],
      });
      errorEdgeSet.add(edge.edge_id);
      continue;
    }

    const pairKey = `${edge.source_node_id}->${edge.target_node_id}`;
    if (seenEdgePairs.has(pairKey)) {
      const srcTitle = nodeMap.get(edge.source_node_id)?.title || edge.source_node_id;
      const dstTitle = nodeMap.get(edge.target_node_id)?.title || edge.target_node_id;
      issues.push({
        code: "DUPLICATE_EDGE",
        message: `存在重复连线：${srcTitle} → ${dstTitle}`,
        node_ids: [edge.source_node_id, edge.target_node_id],
        edge_ids: [seenEdgePairs.get(pairKey)!, edge.edge_id],
      });
      errorEdgeSet.add(seenEdgePairs.get(pairKey)!);
      errorEdgeSet.add(edge.edge_id);
      continue;
    }

    seenEdgePairs.set(pairKey, edge.edge_id);
    validEdges.push(edge);
  }

  for (const node of graph.nodes) {
    if (node.candidate_source_policy === "explicit") {
      const sel = node.selected_source_node_ids ?? [];
      if (sel.length === 0) {
        issues.push({
          code: "INVALID_CANDIDATE_SOURCE",
          message: `执行节点「${node.title || node.node_id}」选择指定上游候选时，至少需要选定 1 个上游节点`,
          node_ids: [node.node_id],
          edge_ids: [],
        });
        errorNodeSet.add(node.node_id);
      }
      for (const sid of sel) {
        if (!seenEdgePairs.has(`${sid}->${node.node_id}`)) {
          const srcTitle = nodeMap.get(sid)?.title || sid;
          issues.push({
            code: "INVALID_CANDIDATE_SOURCE",
            message: `执行节点「${node.title || node.node_id}」指定的上游「${srcTitle}」不是直接父节点`,
            node_ids: [node.node_id],
            edge_ids: [],
          });
          errorNodeSet.add(node.node_id);
        }
      }
    }
    if (node.rework_target_node_id) {
      if (node.kind !== "review") {
        issues.push({
          code: "INVALID_REWORK_TARGET",
          message: `仅审阅节点支持配置打回重做目标`,
          node_ids: [node.node_id],
          edge_ids: [],
        });
        errorNodeSet.add(node.node_id);
      } else if (!seenEdgePairs.has(`${node.rework_target_node_id}->${node.node_id}`)) {
        const srcTitle = nodeMap.get(node.rework_target_node_id)?.title || node.rework_target_node_id;
        issues.push({
          code: "INVALID_REWORK_TARGET",
          message: `审阅节点「${node.title || node.node_id}」指定的打回重做目标「${srcTitle}」不是直接上游节点`,
          node_ids: [node.node_id],
          edge_ids: [],
        });
        errorNodeSet.add(node.node_id);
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
      errorEdgeSet.add(edge.edge_id);
      errorNodeSet.add(edge.source_node_id);
      errorNodeSet.add(edge.target_node_id);
      if (!sampleCyclePath) {
        sampleCyclePath = [edge.source_node_id, ...backPath];
      }
    }
  }

  if (cycleEdgeIds.length > 0) {
    const readablePath = (sampleCyclePath ?? [])
      .map((id) => nodeMap.get(id)?.title || id)
      .join(" → ");
    issues.push({
      code: "CYCLE",
      message: readablePath ? `检测到环路：${readablePath}` : "工作流中存在环路，请断开循环连线",
      node_ids: Array.from(cycleNodeIds),
      edge_ids: cycleEdgeIds,
    });
  }

  if (graph.delivery_mode === "competition") {
    const matches = graph.nodes.length === 6 && nodeMap.get("node_plan")?.kind === "plan"
      && nodeMap.get("node_plan_review")?.kind === "review" && nodeMap.get("node_plan_review")?.review_target === "plan"
      && variantBranches.every(id => nodeMap.get(id)?.kind === "execute" && nodeMap.get(id)?.execution_mode === "modify_code"
        && nodeMap.get(id + "_review")?.kind === "review" && nodeMap.get(id + "_review")?.review_target === "candidate_diff")
      && graph.edges.length === competitionLinks.length && competitionLinks.every(([from, to]) =>
        graph.edges.some(e => e.source_node_id === from && e.target_node_id === to));
    if (!matches) issues.push({
      code: "INVALID_COMPETITION", message: "双方案需要共用规划和方案审阅，A、B 分别实现并单独终审。请恢复双方案模板。",
      node_ids: [], edge_ids: [],
    });
  }
  const hasStructuralErrors = issues.length > 0;
  if (graph.nodes.length === 0) {
    issues.push({
      code: "EMPTY_GRAPH",
      message: "空白画布可继续编辑或保存，至少添加一个节点后才能运行",
      node_ids: [],
      edge_ids: [],
    });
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

  // Mirrors Python `collect_effective_candidate_ids_for_node` across read-only intermediate nodes.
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

  // Mirrors Python `resolve_upstream_candidates_for_write_node`.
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
      const sourceIds =
        policy === "explicit"
          ? (node.selected_source_node_ids ?? []).filter((sid) => seenPairs.has(`${sid}->${node.node_id}`))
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

export type WorkflowParseResult =
  | { ok: true; graph: WorkflowGraphDto }
  | { ok: false; code: string; message: string };

/**
 * Strict, non-throwing runtime validator for untrusted IPC / JSON workflow payloads.
 * Never coerces missing/invalid execution_mode or review_target into another execution intent.
 */
export function parseWorkflowGraphDetailed(value: unknown): WorkflowParseResult {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return { ok: false, code: "INVALID_ARGS", message: "工作流对象格式无效。" };
  }
  const raw = value as Record<string, unknown>;
  const delivery = raw.delivery_mode;
  if (delivery !== undefined && delivery !== "auto_merge" && delivery !== "confirm" && delivery !== "candidate" && delivery !== "competition") {
    return { ok: false, code: "INVALID_ARGS", message: "交付方式无效。" };
  }
  const mode = raw.review_mode;
  if (mode !== undefined && mode !== "standard" && mode !== "light" && mode !== "strict") {
    return { ok: false, code: "INVALID_ARGS", message: "验收模式无效。" };
  }
  if (raw.format_version !== 2) {
    return { ok: false, code: "INVALID_ARGS", message: "工作流仅支持 format_version=2。" };
  }
  if (!Array.isArray(raw.nodes) || !Array.isArray(raw.edges)) {
    return { ok: false, code: "INVALID_ARGS", message: "工作流缺少有效的 nodes 或 edges 数组。" };
  }
  if (raw.nodes.length > MAX_WORKFLOW_NODES) {
    return { ok: false, code: "INVALID_ARGS", message: `节点数量不能超过 ${MAX_WORKFLOW_NODES} 个。` };
  }
  if (raw.edges.length > MAX_WORKFLOW_EDGES) {
    return { ok: false, code: "INVALID_ARGS", message: `连线数量不能超过 ${MAX_WORKFLOW_EDGES} 条。` };
  }

  const nodes: WorkflowNodeDto[] = [];
  for (let i = 0; i < raw.nodes.length; i++) {
    const item = raw.nodes[i];
    if (!item || typeof item !== "object" || Array.isArray(item)) {
      return { ok: false, code: "INVALID_ARGS", message: `第 ${i + 1} 个节点格式无效。` };
    }
    const obj = item as Record<string, unknown>;
    if (typeof obj.node_id !== "string" || !WORKFLOW_NODE_ID_RE.test(obj.node_id)) {
      return { ok: false, code: "INVALID_ARGS", message: `第 ${i + 1} 个节点的 node_id 不合法。` };
    }
    if (typeof obj.kind !== "string" || !VALID_NODE_KINDS.has(obj.kind as WorkflowNodeKind)) {
      return { ok: false, code: "INVALID_ARGS", message: `节点「${obj.node_id}」类型无效。` };
    }
    if (typeof obj.title !== "string") {
      return { ok: false, code: "INVALID_ARGS", message: `节点「${obj.node_id}」缺少名称。` };
    }
    const title = obj.title.trim();
    if (title.length === 0 || title.length > 80) {
      return { ok: false, code: "INVALID_ARGS", message: `节点「${obj.node_id}」名称需为 1–80 字。` };
    }

    if (!obj.model || typeof obj.model !== "object" || Array.isArray(obj.model)) {
      return { ok: false, code: "INVALID_ARGS", message: `节点「${title}」缺少模型配置。` };
    }
    const m = obj.model as Record<string, unknown>;
    if (typeof m.provider !== "string" || !VALID_PROVIDERS.has(m.provider)) {
      return { ok: false, code: "INVALID_ARGS", message: `节点「${title}」的 Provider 无效。` };
    }
    if (!isValidModelId(m.native_model)) {
      return { ok: false, code: "INVALID_ARGS", message: `节点「${title}」的模型 ID 不合法。` };
    }
    if (typeof m.reasoning_level !== "string" || !VALID_REASONING.has(m.reasoning_level)) {
      return { ok: false, code: "INVALID_ARGS", message: `节点「${title}」的推理档位无效。` };
    }

    if (obj.instructions !== undefined && typeof obj.instructions !== "string") {
      return { ok: false, code: "INVALID_ARGS", message: `节点「${title}」的任务说明必须为文本。` };
    }
    const instructions = typeof obj.instructions === "string" ? obj.instructions : "";
    if (instructions.length > 2000) {
      return { ok: false, code: "INVALID_ARGS", message: `节点「${title}」的任务说明不能超过 2000 字。` };
    }

    if (!obj.position || typeof obj.position !== "object" || Array.isArray(obj.position)) {
      return { ok: false, code: "INVALID_ARGS", message: `节点「${title}」缺少坐标信息。` };
    }
    const pos = obj.position as Record<string, unknown>;
    if (typeof pos.x !== "number" || typeof pos.y !== "number" || !Number.isFinite(pos.x) || !Number.isFinite(pos.y)) {
      return { ok: false, code: "INVALID_ARGS", message: `节点「${title}」的坐标无效。` };
    }

    const kind = obj.kind as WorkflowNodeKind;
    let execution_mode: ExecuteNodeMode | undefined;
    let review_target: ReviewNodeTarget | undefined;
    let candidate_source_policy: CandidateSourcePolicy | undefined;
    let selected_source_node_ids: string[] | undefined;
    let gate_policy: GatePolicy | undefined;
    let pause_after_complete: boolean | undefined;
    let rework_target_node_id: string | undefined;
    let max_rework_rounds: number | undefined;

    if (obj.pause_after_complete !== undefined) {
      if (typeof obj.pause_after_complete !== "boolean") {
        return { ok: false, code: "INVALID_ARGS", message: `节点「${title}」的 pause_after_complete 必须为布尔值。` };
      }
      if (obj.pause_after_complete) {
        pause_after_complete = true;
      }
    }

    const hasCandPolicy = obj.candidate_source_policy !== undefined;
    const hasSelectedSources = obj.selected_source_node_ids !== undefined;
    const hasGatePolicy = obj.gate_policy !== undefined;
    if (obj.auto_rework !== undefined && (obj.kind !== "review" || typeof obj.auto_rework !== "boolean")) {
      return { ok: false, code: "INVALID_ARGS", message: "自动重做开关无效。" };
    }
    const hasReworkTarget = obj.rework_target_node_id !== undefined && obj.rework_target_node_id !== "";
    const hasMaxRework = obj.max_rework_rounds !== undefined;

    if (kind === "execute") {
      if (typeof obj.execution_mode !== "string" || !VALID_EXECUTION_MODES.has(obj.execution_mode as ExecuteNodeMode)) {
        return {
          ok: false,
          code: "INVALID_ARGS",
          message: `执行节点「${title}」必须明确指定有效的 execution_mode（answer 或 modify_code）。`,
        };
      }
      if (obj.review_target !== undefined || hasReworkTarget || hasMaxRework) {
        return { ok: false, code: "INVALID_ARGS", message: `执行节点「${title}」携带了不匹配的审阅专属字段。` };
      }
      execution_mode = obj.execution_mode as ExecuteNodeMode;
      if (execution_mode === "modify_code") {
        if (hasCandPolicy) {
          if (
            typeof obj.candidate_source_policy !== "string" ||
            !VALID_CANDIDATE_SOURCE_POLICIES.has(obj.candidate_source_policy as CandidateSourcePolicy)
          ) {
            return {
              ok: false,
              code: "INVALID_ARGS",
              message: `执行节点「${title}」的 candidate_source_policy 无效。`,
            };
          }
          candidate_source_policy = obj.candidate_source_policy as CandidateSourcePolicy;
        }
        if (hasSelectedSources) {
          if (
            !Array.isArray(obj.selected_source_node_ids) ||
            !obj.selected_source_node_ids.every(
              (sid) => typeof sid === "string" && WORKFLOW_NODE_ID_RE.test(sid),
            )
          ) {
            return {
              ok: false,
              code: "INVALID_ARGS",
              message: `执行节点「${title}」的 selected_source_node_ids 格式无效。`,
            };
          }
          selected_source_node_ids = Array.from(new Set(obj.selected_source_node_ids));
        }
        if (candidate_source_policy === "explicit" && (!selected_source_node_ids || selected_source_node_ids.length === 0)) {
          return {
            ok: false,
            code: "INVALID_ARGS",
            message: `执行节点「${title}」选择指定上游候选时，至少需要选定 1 个上游节点。`,
          };
        }
        if (candidate_source_policy !== "explicit" && selected_source_node_ids && selected_source_node_ids.length > 0) {
          return {
            ok: false,
            code: "INVALID_ARGS",
            message: `执行节点「${title}」仅在 candidate_source_policy='explicit' 时可指定 selected_source_node_ids。`,
          };
        }
        if (hasGatePolicy) {
          if (typeof obj.gate_policy !== "string" || !VALID_GATE_POLICIES.has(obj.gate_policy as GatePolicy)) {
            return {
              ok: false,
              code: "INVALID_ARGS",
              message: `执行节点「${title}」的 gate_policy 无效（仅支持 run 或 defer）。`,
            };
          }
          gate_policy = obj.gate_policy as GatePolicy;
        }
      } else if (hasCandPolicy || hasSelectedSources || hasGatePolicy) {
        return {
          ok: false,
          code: "INVALID_ARGS",
          message: `问答执行节点「${title}」不能携带代码候选来源或门禁策略配置。`,
        };
      }
    } else if (kind === "review") {
      if (typeof obj.review_target !== "string" || !VALID_REVIEW_TARGETS.has(obj.review_target as ReviewNodeTarget)) {
        return {
          ok: false,
          code: "INVALID_ARGS",
          message: `审阅节点「${title}」必须明确指定有效的 review_target。`,
        };
      }
      if (obj.execution_mode !== undefined || hasCandPolicy || hasSelectedSources || hasGatePolicy) {
        return { ok: false, code: "INVALID_ARGS", message: `审阅节点「${title}」携带了不匹配的专属字段。` };
      }
      review_target = obj.review_target as ReviewNodeTarget;
      if (hasReworkTarget) {
        if (typeof obj.rework_target_node_id !== "string" || !WORKFLOW_NODE_ID_RE.test(obj.rework_target_node_id)) {
          return { ok: false, code: "INVALID_ARGS", message: `审阅节点「${title}」的 rework_target_node_id 格式无效。` };
        }
        if (obj.rework_target_node_id === obj.node_id) {
          return { ok: false, code: "INVALID_ARGS", message: `审阅节点「${title}」的打回重做目标不能指向自身。` };
        }
        rework_target_node_id = obj.rework_target_node_id;
      }
      if (hasMaxRework) {
        if (!rework_target_node_id) {
          return {
            ok: false,
            code: "INVALID_ARGS",
            message: `审阅节点「${title}」仅在指定打回重做目标时才可设置 max_rework_rounds。`,
          };
        }
        if (
          typeof obj.max_rework_rounds !== "number" ||
          !Number.isInteger(obj.max_rework_rounds) ||
          obj.max_rework_rounds < 1 ||
          obj.max_rework_rounds > MAX_REWORK_ROUNDS
        ) {
          return {
            ok: false,
            code: "INVALID_ARGS",
            message: `审阅节点「${title}」的 max_rework_rounds 必须为 1–${MAX_REWORK_ROUNDS} 的整数。`,
          };
        }
        max_rework_rounds = obj.max_rework_rounds;
      } else if (rework_target_node_id) {
        max_rework_rounds = DEFAULT_REWORK_ROUNDS;
      }
    } else {
      if (
        obj.execution_mode !== undefined ||
        obj.review_target !== undefined ||
        hasCandPolicy ||
        hasSelectedSources ||
        hasGatePolicy ||
        hasReworkTarget ||
        hasMaxRework
      ) {
        return { ok: false, code: "INVALID_ARGS", message: `节点「${title}」携带了不匹配的专属字段。` };
      }
    }

    nodes.push({
      node_id: obj.node_id,
      kind,
      title,
      model: {
        provider: m.provider as StageModelSelection["provider"],
        native_model: m.native_model,
        reasoning_level: m.reasoning_level,
        ...(typeof m.is_custom === "boolean" ? { is_custom: m.is_custom } : {}),
      },
      instructions,
      ...(execution_mode ? { execution_mode } : {}),
      ...(review_target ? { review_target } : {}),
      ...(candidate_source_policy ? { candidate_source_policy } : {}),
      ...(selected_source_node_ids && selected_source_node_ids.length > 0 ? { selected_source_node_ids } : {}),
      ...(gate_policy ? { gate_policy } : {}),
      ...(pause_after_complete ? { pause_after_complete } : {}),
      ...(obj.auto_rework === false ? { auto_rework: false } : {}),
      ...(rework_target_node_id ? { rework_target_node_id } : {}),
      ...(max_rework_rounds !== undefined ? { max_rework_rounds } : {}),
      position: {
        x: Math.min(4000, Math.max(0, Math.round(pos.x))),
        y: Math.min(4000, Math.max(0, Math.round(pos.y))),
      },
    });
  }

  const edges: WorkflowEdgeDto[] = [];
  for (let i = 0; i < raw.edges.length; i++) {
    const item = raw.edges[i];
    if (!item || typeof item !== "object" || Array.isArray(item)) {
      return { ok: false, code: "INVALID_ARGS", message: `第 ${i + 1} 条连线格式无效。` };
    }
    const obj = item as Record<string, unknown>;
    if (typeof obj.edge_id !== "string" || !WORKFLOW_EDGE_ID_RE.test(obj.edge_id)) {
      return { ok: false, code: "INVALID_ARGS", message: `第 ${i + 1} 条连线的 edge_id 不合法。` };
    }
    if (typeof obj.source_node_id !== "string" || !WORKFLOW_NODE_ID_RE.test(obj.source_node_id)) {
      return { ok: false, code: "INVALID_ARGS", message: `连线「${obj.edge_id}」的 source_node_id 不合法。` };
    }
    if (typeof obj.target_node_id !== "string" || !WORKFLOW_NODE_ID_RE.test(obj.target_node_id)) {
      return { ok: false, code: "INVALID_ARGS", message: `连线「${obj.edge_id}」的 target_node_id 不合法。` };
    }
    edges.push({
      edge_id: obj.edge_id,
      source_node_id: obj.source_node_id,
      target_node_id: obj.target_node_id,
    });
  }

  const parsed: WorkflowGraphDto = {
    format_version: 2, nodes, edges,
    ...(mode ? { review_mode: mode } : {}),
    ...(delivery ? { delivery_mode: delivery } : {}),
  };
  const validation = validateWorkflowGraph(parsed);
  if (!validation.validForSave) {
    const firstErr = validation.issues.find((item) => item.code !== "EMPTY_GRAPH");
    return {
      ok: false,
      code: "INVALID_ARGS",
      message: firstErr?.message ?? "工作流图结构校验未通过。",
    };
  }
  return { ok: true, graph: parsed };
}

export function parseWorkflowGraph(value: unknown): WorkflowGraphDto | null {
  const res = parseWorkflowGraphDetailed(value);
  return res.ok ? res.graph : null;
}
