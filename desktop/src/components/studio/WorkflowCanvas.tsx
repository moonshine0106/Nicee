import { type ComponentType, type DragEvent, type PointerEvent as ReactPointerEvent, useEffect, useRef, useState } from "react";
import { Copy, Edit, Layers, ShieldCheck, TerminalSquare, Trash } from "reicon-react";
import type {
  WorkflowAdvisory,
  WorkflowEdgeDto,
  WorkflowGraphDto,
  WorkflowNodeDto,
  WorkflowNodeKind,
  WorkflowNodeRunDto,
  WorkflowValidationResult,
} from "../../shared/types";
import { snapToWorkflowGrid } from "../../shared/workflowGraph";
import { NiceIcon, type ReiconComponentProps } from "../ui/NiceIcon";

export const NODE_WIDTH = 184;
export const NODE_HEIGHT = 88;
const PORT_OFFSET_Y = NODE_HEIGHT / 2;

export const NODE_KIND_ICON: Record<WorkflowNodeKind, ComponentType<ReiconComponentProps>> = {
  plan: Edit,
  execute: TerminalSquare,
  review: ShieldCheck,
  summarize: Layers,
};

export const NODE_KIND_LABEL: Record<WorkflowNodeKind, string> = {
  plan: "规划",
  execute: "执行",
  review: "审阅",
  summarize: "汇总",
};

function computeEdgePath(x1: number, y1: number, x2: number, y2: number): string {
  const dx = x2 - x1;
  if (dx >= 24) {
    const curve = Math.max(48, Math.min(180, dx * 0.45));
    return `M ${x1} ${y1} C ${x1 + curve} ${y1}, ${x2 - curve} ${y2}, ${x2} ${y2}`;
  }
  // Backward / loop edge: route cleanly underneath so cycle edges are unmistakable.
  const span = Math.max(80, Math.min(220, Math.abs(dx) * 0.45 + 64));
  const drop = Math.abs(y2 - y1) < 40 ? 96 : 56;
  const midY = Math.max(y1, y2) + drop;
  return `M ${x1} ${y1} C ${x1 + span} ${midY}, ${x2 - span} ${midY}, ${x2} ${y2}`;
}

export function runNodeStatusLabel(status: string): string {
  switch (status) {
    case "ready":
      return "排队中";
    case "running":
      return "运行中";
    case "awaiting_approval":
      return "待授权";
    case "awaiting_human":
      return "待人工确认";
    case "paused_conflict":
      return "合并冲突";
    case "paused_unknown":
      return "待恢复";
    case "completed":
      return "已完成";
    case "failed":
      return "已失败";
    case "blocked":
      return "已阻塞";
    case "cancelled":
      return "已停止";
    default:
      return "待命";
  }
}

export function runNodeVerdictLabel(verdict: string | null | undefined): string | null {
  if (!verdict) return null;
  if (verdict === "approved") return "审阅通过";
  if (verdict === "changes_requested") return "建议修改";
  if (verdict === "needs_human") return "需人工介入";
  return verdict;
}

interface WorkflowCanvasProps {
  graph: WorkflowGraphDto;
  validation: WorkflowValidationResult;
  advisories?: WorkflowAdvisory[];
  selectedNodeId: string | null;
  selectedEdgeId?: string | null;
  readOnly?: boolean;
  nodeRunById?: ReadonlyMap<string, WorkflowNodeRunDto>;
  onSelectNode: (nodeId: string | null) => void;
  onSelectEdge?: (edgeId: string | null) => void;
  onDropNewNode?: (kind: WorkflowNodeKind, position: { x: number; y: number }) => void;
  onMoveNode?: (nodeId: string, position: { x: number; y: number }) => void;
  onConnectNodes?: (sourceNodeId: string, targetNodeId: string) => void;
  onDuplicateNode?: (nodeId: string) => void;
  onDeleteNode?: (nodeId: string) => void;
}

interface DragState {
  nodeId: string;
  startClientX: number;
  startClientY: number;
  originX: number;
  originY: number;
}

interface WireDraft {
  sourceNodeId: string;
  x: number;
  y: number;
}

export function WorkflowCanvas({
  graph,
  validation,
  advisories = [],
  selectedNodeId,
  selectedEdgeId = null,
  readOnly = false,
  nodeRunById,
  onSelectNode,
  onSelectEdge,
  onDropNewNode,
  onMoveNode,
  onConnectNodes,
  onDuplicateNode,
  onDeleteNode,
}: WorkflowCanvasProps) {
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const surfaceRef = useRef<HTMLDivElement | null>(null);
  const [dragState, setDragState] = useState<DragState | null>(null);
  const [wireDraft, setWireDraft] = useState<WireDraft | null>(null);
  const [armedSourceId, setArmedSourceId] = useState<string | null>(null);
  const [dropActive, setDropActive] = useState(false);
  const [containerWidth, setContainerWidth] = useState(0);

  useEffect(() => {
    const el = scrollRef.current;
    if (!el || !readOnly || typeof ResizeObserver === "undefined") {
      setContainerWidth(0);
      return;
    }
    const update = () => setContainerWidth(el.clientWidth);
    update();
    const ro = new ResizeObserver(update);
    ro.observe(el);
    return () => ro.disconnect();
  }, [readOnly]);

  const errorNodeSet = new Set(validation.errorNodeIds);
  const errorEdgeSet = new Set(validation.errorEdgeIds);
  const warningNodeSet = new Set(advisories.flatMap((adv) => adv.node_ids));
  const nodeById = new Map(graph.nodes.map((n) => [n.node_id, n]));

  const toCanvasCoords = (clientX: number, clientY: number) => {
    const rect = surfaceRef.current?.getBoundingClientRect();
    if (!rect) return { x: 64, y: 64 };
    return {
      x: clientX - rect.left,
      y: clientY - rect.top,
    };
  };

  const maxX = graph.nodes.reduce(
    (acc, n) => Math.max(acc, n.position.x + NODE_WIDTH + (readOnly ? 16 : 32)),
    readOnly ? 520 : 840,
  );
  const maxY = graph.nodes.reduce(
    (acc, n) => Math.max(acc, n.position.y + NODE_HEIGHT + (readOnly ? 44 : 128)),
    readOnly ? 248 : 544,
  );

  const fitScale =
    readOnly && containerWidth > 0 && maxX > containerWidth
      ? Math.max(0.62, (containerWidth - 8) / maxX)
      : 1;
  const scaledWidth = fitScale < 1 ? Math.ceil(maxX * fitScale) : maxX;
  const scaledHeight = fitScale < 1 ? Math.ceil(maxY * fitScale) : maxY;

  const handleDragOver = (e: DragEvent<HTMLDivElement>) => {
    if (readOnly) return;
    if (e.dataTransfer.types.includes("application/x-nice-node-kind")) {
      e.preventDefault();
      e.dataTransfer.dropEffect = "copy";
      if (!dropActive) setDropActive(true);
    }
  };

  const handleDrop = (e: DragEvent<HTMLDivElement>) => {
    if (readOnly || !onDropNewNode) return;
    e.preventDefault();
    setDropActive(false);
    const kind = e.dataTransfer.getData("application/x-nice-node-kind") as WorkflowNodeKind;
    if (kind !== "plan" && kind !== "execute" && kind !== "review" && kind !== "summarize") {
      return;
    }
    const coords = toCanvasCoords(e.clientX, e.clientY);
    onDropNewNode(kind, {
      x: snapToWorkflowGrid(coords.x - NODE_WIDTH / 2),
      y: snapToWorkflowGrid(coords.y - NODE_HEIGHT / 2),
    });
  };

  const startNodeDrag = (e: ReactPointerEvent<HTMLDivElement>, node: WorkflowNodeDto) => {
    if (readOnly || !onMoveNode) return;
    if (e.button !== 0) return;
    const target = e.target as HTMLElement;
    if (target.closest("button")) return;
    e.stopPropagation();
    onSelectNode(node.node_id);
    onSelectEdge?.(null);
    e.currentTarget.setPointerCapture(e.pointerId);
    setDragState({
      nodeId: node.node_id,
      startClientX: e.clientX,
      startClientY: e.clientY,
      originX: node.position.x,
      originY: node.position.y,
    });
  };

  const moveNodeDrag = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (readOnly || !dragState || !onMoveNode) return;
    const nextX = snapToWorkflowGrid(dragState.originX + (e.clientX - dragState.startClientX));
    const nextY = snapToWorkflowGrid(dragState.originY + (e.clientY - dragState.startClientY));
    onMoveNode(dragState.nodeId, { x: nextX, y: nextY });
  };

  const endNodeDrag = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (!dragState) return;
    if (e.currentTarget.hasPointerCapture(e.pointerId)) {
      e.currentTarget.releasePointerCapture(e.pointerId);
    }
    setDragState(null);
  };

  const startWireDrag = (e: ReactPointerEvent<HTMLButtonElement>, sourceNodeId: string) => {
    if (readOnly) return;
    if (e.button !== 0) return;
    e.stopPropagation();
    e.currentTarget.setPointerCapture(e.pointerId);
    const pt = toCanvasCoords(e.clientX, e.clientY);
    setWireDraft({ sourceNodeId, x: pt.x, y: pt.y });
  };

  const moveWireDrag = (e: ReactPointerEvent<HTMLButtonElement>) => {
    if (readOnly || !wireDraft) return;
    const pt = toCanvasCoords(e.clientX, e.clientY);
    setWireDraft((prev) => (prev ? { ...prev, x: pt.x, y: pt.y } : null));
  };

  const endWireDrag = (e: ReactPointerEvent<HTMLButtonElement>) => {
    if (readOnly || !wireDraft) return;
    const srcId = wireDraft.sourceNodeId;
    if (e.currentTarget.hasPointerCapture(e.pointerId)) {
      e.currentTarget.releasePointerCapture(e.pointerId);
    }
    setWireDraft(null);
    const under = document.elementFromPoint(e.clientX, e.clientY) as HTMLElement | null;
    const targetNodeEl = under?.closest<HTMLElement>("[data-workflow-node-id]");
    const targetId = targetNodeEl?.dataset.workflowNodeId ?? null;
    if (targetId && targetId !== srcId && onConnectNodes) {
      onConnectNodes(srcId, targetId);
      setArmedSourceId(null);
    }
  };

  const renderEdge = (edge: WorkflowEdgeDto) => {
    const src = nodeById.get(edge.source_node_id);
    const dst = nodeById.get(edge.target_node_id);
    if (!src || !dst) return null;

    const x1 = src.position.x + NODE_WIDTH;
    const y1 = src.position.y + PORT_OFFSET_Y;
    const x2 = dst.position.x;
    const y2 = dst.position.y + PORT_OFFSET_Y;
    const d = computeEdgePath(x1, y1, x2, y2);
    const isError = errorEdgeSet.has(edge.edge_id);
    const isSelected = selectedEdgeId === edge.edge_id;

    const markerUrl = isError
      ? "url(#wf-arrow-err)"
      : isSelected
        ? "url(#wf-arrow-selected)"
        : "url(#wf-arrow-default)";

    return (
      <g
        key={edge.edge_id}
        className={`wf-edge-group ${isError ? "is-error" : ""} ${isSelected ? "is-selected" : ""}`}
        data-workflow-edge-id={edge.edge_id}
      >
        <path
          d={d}
          className="wf-edge-hit"
          onClick={(e) => {
            if (readOnly) return;
            e.stopPropagation();
            onSelectEdge?.(edge.edge_id);
            onSelectNode(null);
          }}
        />
        <path d={d} className="wf-edge-path" markerEnd={markerUrl} />
      </g>
    );
  };

  const draftStartNode = wireDraft ? nodeById.get(wireDraft.sourceNodeId) : null;

  return (
    <div
      ref={scrollRef}
      className={`wf-canvas-scroll ${dropActive ? "is-drop-active" : ""} ${readOnly ? "is-readonly" : ""}`}
      onDragOver={handleDragOver}
      onDragLeave={() => setDropActive(false)}
      onDrop={handleDrop}
      onClick={() => {
        if (!readOnly) {
          onSelectNode(null);
        }
        onSelectEdge?.(null);
        setArmedSourceId(null);
      }}
    >
      <div
        style={
          fitScale < 1
            ? { width: `${scaledWidth}px`, height: `${scaledHeight}px`, position: "relative" }
            : { minWidth: "100%", minHeight: "100%", position: "relative" }
        }
      >
        <div
          ref={surfaceRef}
          className="wf-canvas-surface"
          style={{
            width: `${maxX}px`,
            height: `${maxY}px`,
            ["--wf-port-offset-y" as string]: `${PORT_OFFSET_Y}px`,
            ...(fitScale < 1 ? { transform: `scale(${fitScale})`, transformOrigin: "top left" } : {}),
          }}
          role="region"
          aria-label="工作流画布"
        >
        {/* SVG Edges Layer */}
        <svg className="wf-edges-svg" width={maxX} height={maxY} aria-hidden="true">
          <defs>
            <marker id="wf-arrow-default" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
              <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="rgba(24, 24, 24, 0.36)" />
            </marker>
            <marker id="wf-arrow-selected" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
              <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="#0071e3" />
            </marker>
            <marker id="wf-arrow-err" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
              <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="#d92d20" />
            </marker>
          </defs>

          {graph.edges.map(renderEdge)}

          {wireDraft && draftStartNode && (
            <path
              d={computeEdgePath(
                draftStartNode.position.x + NODE_WIDTH,
                draftStartNode.position.y + PORT_OFFSET_Y,
                wireDraft.x,
                wireDraft.y,
              )}
              className="wf-edge-draft"
              markerEnd="url(#wf-arrow-selected)"
            />
          )}
        </svg>

        {/* Empty Canvas Prompt */}
        {graph.nodes.length === 0 && (
          <div className="wf-empty-prompt">从左侧拖入或点击模块开始搭建</div>
        )}

        {/* Canvas Nodes */}
        {graph.nodes.map((node) => {
          const isSelected = selectedNodeId === node.node_id;
          const isError = errorNodeSet.has(node.node_id);
          const isWarning = !isError && warningNodeSet.has(node.node_id);
          const isGatesDeferred =
            node.kind === "execute" && node.execution_mode === "modify_code" && node.gate_policy === "defer";
          const isArmed = armedSourceId === node.node_id;
          const IconComp = NODE_KIND_ICON[node.kind];
          const nodeRun = nodeRunById?.get(node.node_id);
          const runStatus = nodeRun?.status ?? "pending";
          const runDotClass =
            runStatus === "running"
              ? "status-dot is-accent"
              : runStatus === "completed"
                ? "status-dot is-ok"
                : runStatus === "failed" || runStatus === "paused_conflict"
                  ? "status-dot is-err"
                  : runStatus === "blocked" ||
                      runStatus === "ready" ||
                      runStatus === "awaiting_approval" ||
                      runStatus === "awaiting_human" ||
                      runStatus === "paused_unknown"
                    ? "status-dot is-warn"
                    : "status-dot is-idle";
          const verdictLabel = runNodeVerdictLabel(nodeRun?.review_verdict);

          return (
            <div
              key={node.node_id}
              data-workflow-node-id={node.node_id}
              data-run-status={nodeRun ? runStatus : undefined}
              className={`wf-node ${isSelected ? "is-selected" : ""} ${isError ? "is-error" : ""} ${isWarning ? "is-warning" : ""} ${readOnly ? "is-readonly" : ""} ${nodeRun ? `is-run-${runStatus}` : ""}`}
              style={{
                left: `${node.position.x}px`,
                top: `${node.position.y}px`,
                width: `${NODE_WIDTH}px`,
                minHeight: `${NODE_HEIGHT}px`,
              }}
              onPointerDown={(e) => startNodeDrag(e, node)}
              onPointerMove={moveNodeDrag}
              onPointerUp={endNodeDrag}
              onClick={(e) => {
                e.stopPropagation();
                if (!readOnly && armedSourceId && armedSourceId !== node.node_id && onConnectNodes) {
                  onConnectNodes(armedSourceId, node.node_id);
                  setArmedSourceId(null);
                  return;
                }
                onSelectNode(node.node_id);
                onSelectEdge?.(null);
              }}
            >
              {nodeRun && <span className={`wf-node-run-bar is-${runStatus}`} aria-hidden="true" />}

              {!readOnly && (
                <>
                  {/* Input Port */}
                  <button
                    type="button"
                    className={armedSourceId && armedSourceId !== node.node_id ? "wf-port is-input is-target-ready" : "wf-port is-input"}
                    aria-label={`连接到 ${node.title}`}
                    onClick={(e) => {
                      e.stopPropagation();
                      if (armedSourceId && armedSourceId !== node.node_id && onConnectNodes) {
                        onConnectNodes(armedSourceId, node.node_id);
                        setArmedSourceId(null);
                      }
                    }}
                  />

                  {/* Output Port */}
                  <button
                    type="button"
                    className={isArmed ? "wf-port is-output is-armed" : "wf-port is-output"}
                    aria-label={`从 ${node.title} 输出连线`}
                    onPointerDown={(e) => startWireDrag(e, node.node_id)}
                    onPointerMove={moveWireDrag}
                    onPointerUp={endWireDrag}
                    onClick={(e) => {
                      e.stopPropagation();
                      setArmedSourceId((cur) => (cur === node.node_id ? null : node.node_id));
                    }}
                  />
                </>
              )}

              <div className="wf-node-head">
                <span className="wf-node-kind-icon">
                  <NiceIcon icon={IconComp} />
                </span>
                <span className="wf-node-title" title={node.title}>
                  {node.title}
                </span>
                {!readOnly && (
                  <div className="wf-node-actions">
                    <button
                      type="button"
                      className="wf-node-action-btn"
                      aria-label={`复制 ${node.title}`}
                      onClick={(e) => {
                        e.stopPropagation();
                        onDuplicateNode?.(node.node_id);
                      }}
                    >
                      <NiceIcon icon={Copy} />
                    </button>
                    <button
                      type="button"
                      className="wf-node-action-btn is-danger"
                      aria-label={`删除 ${node.title}`}
                      onClick={(e) => {
                        e.stopPropagation();
                        onDeleteNode?.(node.node_id);
                      }}
                    >
                      <NiceIcon icon={Trash} />
                    </button>
                  </div>
                )}
              </div>

              <div className="wf-node-meta tabular-nums">
                <span className="mono wf-node-model">{node.model.native_model || "未配置模型"}</span>
                <span>{node.model.reasoning_level}</span>
              </div>

              {(isGatesDeferred || Boolean(node.rework_target_node_id) || Boolean(node.pause_after_complete)) && !nodeRun && (
                <div className="wf-node-tags">
                  {isGatesDeferred && <span className="wf-node-badge-defer">暂缓门禁</span>}
                  {node.rework_target_node_id && <span className="wf-node-badge-defer">打回重做</span>}
                  {node.pause_after_complete && <span className="wf-node-badge-defer">人工卡点</span>}
                </div>
              )}

              {nodeRun && (
                <div className="wf-node-run-foot tabular-nums">
                  <span className="wf-node-run-state">
                    <span className={runDotClass} aria-hidden="true" />
                    <span>{runNodeStatusLabel(runStatus)}</span>
                  </span>
                  {verdictLabel && <span className="wf-node-verdict">{verdictLabel}</span>}
                </div>
              )}
            </div>
          );
        })}
        </div>
      </div>
    </div>
  );
}
