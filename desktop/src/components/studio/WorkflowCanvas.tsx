import { type ComponentType, type DragEvent, type PointerEvent as ReactPointerEvent, useLayoutEffect, useRef, useState } from "react";
import { Add, Copy, Edit, Layers, Layout, Maximize, Minus, Nodes, ShieldCheck, TerminalSquare, Trash } from "reicon-react";
import type {
  WorkflowAdvisory,
  WorkflowEdgeDto,
  WorkflowGraphDto,
  WorkflowNodeDto,
  WorkflowNodeKind,
  WorkflowNodeRunDto,
  WorkflowValidationResult,
} from "../../shared/types";
import { providerLabel } from "../../shared/types";
import { snapToWorkflowGrid } from "../../shared/workflowGraph";
import { NiceIcon, type ReiconComponentProps } from "../ui/NiceIcon";

export const NODE_WIDTH = 184;
export const NODE_HEIGHT = 136;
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
  if (dx >= 0) {
    const curve = Math.min(180, dx * 0.5);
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
  onArrange?: () => void;
  onMoveNode?: (nodeId: string, position: { x: number; y: number }, gesture: object) => void;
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
  onArrange,
  onMoveNode,
  onConnectNodes,
  onDuplicateNode,
  onDeleteNode,
}: WorkflowCanvasProps) {
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const surfaceRef = useRef<HTMLDivElement | null>(null);
  const [dragState, setDragState] = useState<DragState | null>(null);
  const [wireDraft, setWireDraft] = useState<WireDraft | null>(null);
  const [armedId, setArmedSourceId] = useState<string | null>(null);
  const [dropActive, setDropActive] = useState(false);
  const [viewport, setViewport] = useState({ width: 0, height: 0 });
  const [camera, setCamera] = useState<{ scale: number; x: number; y: number } | null>(null);
  const connectedByDrag = useRef(false);
  const pan = useRef<{ x: number; y: number; originX: number; originY: number; moved: boolean } | null>(null);

  useLayoutEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    const update = () => setViewport({ width: el.clientWidth, height: el.clientHeight });
    const observer = new ResizeObserver(update);
    observer.observe(el);
    update();
    return () => observer.disconnect();
  }, []);

  const left = graph.nodes.length ? Math.min(...graph.nodes.map(n => n.position.x)) : 0;
  const top = graph.nodes.length ? Math.min(...graph.nodes.map(n => n.position.y)) : 0;
  const maxX = Math.max(0, ...graph.nodes.map(n => n.position.x)) + NODE_WIDTH;
  const maxY = Math.max(0, ...graph.nodes.map(n => n.position.y)) + NODE_HEIGHT;
  // The minimap uses a 100 × 46 inner viewport. Center both axes at the same scale.
  const mapScale = Math.min(100 / (maxX - left), 46 / (maxY - top));
  const mapX = (x: number) => 50 + (x - (maxX + left) / 2) * mapScale;
  const mapY = (y: number) => 23 + (y - (maxY + top) / 2) * mapScale;
  const fitScale = Math.max(0.05, Math.min(1,
    (viewport.width - 56) / (maxX - left),
    (viewport.height - (readOnly ? 32 : 208)) / (maxY - top),
  ));
  const view = camera ?? {
    scale: fitScale,
    x: (viewport.width - (maxX + left) * fitScale) / 2,
    y: (viewport.height - (maxY + top) * fitScale) / 2,
  };

  const zoom = (factor: number) => {
    const scale = Math.min(2, Math.max(0.05, view.scale * factor));
    setCamera({
      scale,
      x: viewport.width / 2 + (view.x - viewport.width / 2) * scale / view.scale,
      y: viewport.height / 2 + (view.y - viewport.height / 2) * scale / view.scale,
    });
  };

  const errorNodeSet = new Set(validation.errorNodeIds);
  const errorEdgeSet = new Set(validation.errorEdgeIds);
  const warningNodeSet = new Set(advisories.flatMap((adv) => adv.node_ids));
  const nodeById = new Map(graph.nodes.map((n) => [n.node_id, n]));

  const armedSourceId = armedId && nodeById.has(armedId) ? armedId : null;
  useLayoutEffect(() => {
    if (armedId && !armedSourceId) setArmedSourceId(null);
  }, [armedId, armedSourceId]);

  const toCanvasCoords = (clientX: number, clientY: number) => {
    const rect = surfaceRef.current?.getBoundingClientRect();
    if (!rect) return { x: 64, y: 64 };
    return {
      x: (clientX - rect.left) / view.scale,
      y: (clientY - rect.top) / view.scale,
    };
  };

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
    setCamera(view);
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
    const nextX = snapToWorkflowGrid(dragState.originX + (e.clientX - dragState.startClientX) / view.scale);
    const nextY = snapToWorkflowGrid(dragState.originY + (e.clientY - dragState.startClientY) / view.scale);
    if (!camera && nextX === dragState.originX && nextY === dragState.originY) return;
    if (!camera) setCamera(view);
    onMoveNode(dragState.nodeId, { x: nextX, y: nextY }, dragState);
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
    connectedByDrag.current = false;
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
    if (targetId !== srcId) {
      connectedByDrag.current = true;
      setArmedSourceId(null);
    }
    if (targetId && targetId !== srcId && onConnectNodes) {
      onConnectNodes(srcId, targetId);
    }
  };

  const renderEdge = (edge: WorkflowEdgeDto) => {
    const src = nodeById.get(edge.source_node_id);
    const dst = nodeById.get(edge.target_node_id);
    if (!src || !dst) return null;

    const x1 = src.position.x + NODE_WIDTH;
    const y1 = src.position.y + PORT_OFFSET_Y;
    const x2 = dst.position.x - (readOnly ? 2 : 7);
    const y2 = dst.position.y + PORT_OFFSET_Y;
    const d = computeEdgePath(x1, y1, x2, y2);
    const isError = errorEdgeSet.has(edge.edge_id);
    const adjacent = selectedNodeId === src.node_id || selectedNodeId === dst.node_id;
    const flowing = nodeRunById?.get(dst.node_id)?.status === "running";
    const isSelected = selectedEdgeId === edge.edge_id || adjacent || flowing;

    const markerUrl = isError
      ? "url(#wf-arrow-err)"
      : isSelected
        ? "url(#wf-arrow-selected)"
        : "url(#wf-arrow-default)";

    return (
      <g
        key={edge.edge_id}
        className={`wf-edge-group ${flowing ? "is-flowing" : ""} ${isError ? "is-error" : ""} ${isSelected ? "is-selected" : ""}`}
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
      onKeyDown={event => {
        if (event.key === "Escape") {
          setArmedSourceId(null);
          setWireDraft(null);
        }
      }}
      onPointerDown={event => {
        if (event.button !== 0 || (event.target as Element).closest(".wf-node, .wf-edge-hit, .canvas-map, .canvas-tools")) return;
        event.currentTarget.setPointerCapture(event.pointerId);
        pan.current = { x: event.clientX, y: event.clientY, originX: view.x, originY: view.y, moved: false };
      }}
      onPointerMove={event => {
        const start = pan.current;
        if (!start) return;
        const dx = event.clientX - start.x;
        const dy = event.clientY - start.y;
        if (!start.moved && Math.hypot(dx, dy) < 4) return;
        start.moved = true;
        setCamera({ scale: view.scale, x: start.originX + dx, y: start.originY + dy });
      }}
      onPointerUp={() => {
        if (pan.current && !pan.current.moved && !readOnly) {
          onSelectNode(null);
          onSelectEdge?.(null);
          setArmedSourceId(null);
        }
        pan.current = null;
      }}
      onPointerCancel={() => { pan.current = null; setDragState(null); setWireDraft(null); }}
      onDragOver={handleDragOver}
      onDragLeave={() => setDropActive(false)}
      onDrop={handleDrop}
    >
      <div className="canvas-tools" onClick={e => e.stopPropagation()}>
        <button type="button" disabled={view.scale <= 0.05} aria-label="缩小" onClick={() => zoom(1 / 1.2)}><NiceIcon icon={Minus} /></button>
        <button type="button" className="zoom-value" title="实际大小" onClick={() => zoom(1 / view.scale)}>
          {Math.round(view.scale * 100)}%
        </button>
        <button type="button" disabled={view.scale >= 2} aria-label="放大" onClick={() => zoom(1.2)}><NiceIcon icon={Add} /></button>
        <button type="button" aria-label="适应画布" title="适应画布" onClick={() => setCamera(null)}><NiceIcon icon={Maximize} /></button>
        {onArrange && <button type="button" className="arrange-button" disabled={!graph.nodes.length || validation.errorEdgeIds.length > 0}
          onClick={() => { onArrange(); setCamera(null); }}><NiceIcon icon={Layout} />自动排列</button>}
      </div>
      {!readOnly && graph.nodes.length > 0 && (
        <div className="canvas-map" aria-label="工作流缩略图" onClick={e => e.stopPropagation()}>
          <svg aria-hidden="true" viewBox="0 0 100 46">
            {graph.edges.map(edge => {
              const from = nodeById.get(edge.source_node_id)?.position;
              const to = nodeById.get(edge.target_node_id)?.position;
              return from && to && (
                <line key={edge.edge_id}
                  x1={mapX(from.x + NODE_WIDTH / 2)} y1={mapY(from.y + PORT_OFFSET_Y)}
                  x2={mapX(to.x + NODE_WIDTH / 2)} y2={mapY(to.y + PORT_OFFSET_Y)} />
              );
            })}
          </svg>
          {graph.nodes.map(node => (
            <button type="button" key={node.node_id} data-kind={node.kind} title={node.title}
              aria-label={`定位到${node.title}`} aria-pressed={node.node_id === selectedNodeId}
              style={{
                left: mapX(node.position.x),
                top: mapY(node.position.y),
                width: NODE_WIDTH * mapScale,
                height: NODE_HEIGHT * mapScale,
              }}
              onClick={() => {
                onSelectNode(node.node_id);
                onSelectEdge?.(null);
                setCamera({ scale: 1, x: viewport.width / 2 - node.position.x - NODE_WIDTH / 2,
                  y: viewport.height / 2 - node.position.y - NODE_HEIGHT / 2 });
              }} />
          ))}
        </div>
      )}
      {!readOnly && graph.nodes.length === 0 && <div className="wf-empty-prompt">
        <NiceIcon icon={Nodes} />
        <strong>添加第一个节点</strong>
        <span>点击上方节点或拖入画布，也可以从模板开始</span>
      </div>}
      <div
          ref={surfaceRef}
          className="wf-canvas-surface"
          style={{
            width: maxX,
            height: maxY,
            ["--wf-port-offset-y" as string]: `${PORT_OFFSET_Y}px`,
            transform: `translate(${view.x}px, ${view.y}px) scale(${view.scale})`,
          }}
          role="region"
          aria-label="工作流画布"
        >
        {/* SVG Edges Layer */}
        <svg className="wf-edges-svg" width={maxX} height={maxY} aria-hidden="true">
          <defs>
            <marker id="wf-arrow-default" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
              <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="var(--graph-edge)" />
            </marker>
            <marker id="wf-arrow-selected" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
              <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="var(--accent-primary)" />
            </marker>
            <marker id="wf-arrow-err" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
              <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="var(--status-err)" />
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
              data-kind={node.kind}
              tabIndex={0}
              aria-label={node.title}
              onKeyDown={event => {
                if (event.target === event.currentTarget && (event.key === "Enter" || event.key === " ")) {
                  event.preventDefault();
                  onSelectNode(node.node_id);
                  onSelectEdge?.(null);
                }
              }}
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
                      if (e.detail && connectedByDrag.current) return;
                      setArmedSourceId((cur) => (cur === node.node_id ? null : node.node_id));
                    }}
                  />
                </>
              )}

              <div className="wf-node-head">
                <span className="wf-node-kind-icon">
                  <NiceIcon icon={IconComp} />
                </span>
                <span className="wf-node-title" data-long={!readOnly && node.title.length > 6} title={node.title}>
                  {node.title || NODE_KIND_LABEL[node.kind] + "节点"}
                </span>
                {!readOnly && (
                  <div className="wf-node-actions" data-below={view.y + node.position.y * view.scale < 44 * view.scale}>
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
                <span className="mono wf-node-model" title={node.model.native_model}>
                  {(readOnly ? node.model.native_model : node.model.native_model.split("/").at(-1)) || "未配置模型"}
                </span>
                <span>{readOnly ? node.model.provider : providerLabel(node.model.provider)} · {node.model.reasoning_level}</span>
              </div>

              {(isGatesDeferred || Boolean(node.rework_target_node_id) || Boolean(node.pause_after_complete)) && !nodeRun && (
                <div className="wf-node-tags">
                  {isGatesDeferred && <span className="wf-node-badge-defer">暂缓门禁</span>}
                  {node.rework_target_node_id && <span className="wf-node-badge-defer wf-rework">打回重做</span>}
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
  );
}
