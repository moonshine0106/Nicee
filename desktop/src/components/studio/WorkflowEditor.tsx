import { useMemo, useState } from "react";
import { AlertTriangle, ChevronLeft, Layers } from "reicon-react";
import type { ModelOption } from "../../state/missionState";
import type {
  BridgeErrorPayload,
  MissionPreset,
  StageId,
  StageModelSelection,
  WorkflowGraphDto,
  WorkflowNodeDto,
  WorkflowNodeKind,
} from "../../shared/types";
import {
  analyzeWorkflowAdvisories,
  arrangeWorkflow,
  cloneWorkflowGraph,
  createWorkflowEdgeId,
  createWorkflowFromTemplate,
  createWorkflowNode,
  deriveStageModelsFromWorkflow,
  snapToWorkflowGrid,
  validateWorkflowGraph,
  WORKFLOW_NODE_META,
  WORKFLOW_TEMPLATES,
  type WorkflowTemplateId,
} from "../../shared/workflowGraph";
import { NiceIcon } from "../ui/NiceIcon";
import { PopupMenu, type PopupMenuItem } from "../ui/PopupMenu";
import { NODE_HEIGHT, NODE_KIND_ICON, NODE_WIDTH, WorkflowCanvas } from "./WorkflowCanvas";
import { NodeInspector } from "./NodeInspector";

interface WorkflowEditorProps {
  activePreset: MissionPreset | null;
  initialGraph: WorkflowGraphDto;
  stageModels: Record<StageId, StageModelSelection>;
  catalog: ModelOption[];
  scanningModels: boolean;
  onCheckModels: () => void;
  isBusy: boolean;
  errorBanner: BridgeErrorPayload | null;
  onSaveWorkflowPreset: (payload: {
    preset_id?: string;
    name: string;
    stage_models: Record<StageId, StageModelSelection>;
    workflow: WorkflowGraphDto;
  }) => Promise<boolean>;
  onClose: () => void;
}

const BUILTIN_PRESET_ID = "default-three-model-loop";

export function WorkflowEditor({
  activePreset,
  initialGraph,
  stageModels,
  catalog,
  scanningModels,
  onCheckModels,
  isBusy,
  errorBanner,
  onSaveWorkflowPreset,
  onClose,
}: WorkflowEditorProps) {
  const isEditingBuiltIn = !activePreset || activePreset.preset_id === BUILTIN_PRESET_ID;
  const [nameDraft, setNameDraft] = useState(
    isEditingBuiltIn ? `${activePreset?.name.split(" (")[0] ?? "自定义工作流"} 副本` : activePreset.name,
  );
  const [canvasRevision, resetCanvas] = useState(0);
  const [graph, setGraph] = useState<WorkflowGraphDto>(() => cloneWorkflowGraph(initialGraph));
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(initialGraph.nodes[0]?.node_id ?? null);
  const [selectedEdgeId, setSelectedEdgeId] = useState<string | null>(null);
  const [saveAsNew, setSaveAsNew] = useState(isEditingBuiltIn);
  const [advisoryFocusIdx, setAdvisoryFocusIdx] = useState(0);

  const validation = useMemo(() => validateWorkflowGraph(graph), [graph]);
  const advisories = useMemo(() => analyzeWorkflowAdvisories(graph), [graph]);
  const firstStructuralError = validation.issues.find((item) => item.code !== "EMPTY_GRAPH") ?? null;
  const activeAdvisory = advisories.length > 0 ? advisories[advisoryFocusIdx % advisories.length] : null;

  const insertNode = (node: WorkflowNodeDto, dropped = false) => {
    // Keep explicit drops where the pointer landed. Find free space for clicks and copies.
    const position = { ...node.position };
    if (!dropped) {
      while (graph.nodes.some(n => Math.abs(n.position.x - position.x) < NODE_WIDTH + 16 &&
        Math.abs(n.position.y - position.y) < NODE_HEIGHT + 16)) {
        position.y += 192;
      }
      resetCanvas(revision => revision + 1);
    }
    setGraph(prev => ({ ...prev, nodes: [...prev.nodes, { ...node, position }] }));
    setSelectedNodeId(node.node_id);
    setSelectedEdgeId(null);
  };

  const addNode = (kind: WorkflowNodeKind, position?: { x: number; y: number }) => {
    insertNode(createWorkflowNode(kind, graph.nodes, stageModels, position), !!position);
  };

  const updateNode = (nodeId: string, updater: (node: WorkflowNodeDto) => WorkflowNodeDto) => {
    setGraph((prev) => ({
      ...prev,
      nodes: prev.nodes.map((n) => (n.node_id === nodeId ? updater(n) : n)),
    }));
  };

  const moveNode = (nodeId: string, position: { x: number; y: number }) => {
    setGraph((prev) => ({
      ...prev,
      nodes: prev.nodes.map((n) =>
        n.node_id === nodeId
          ? { ...n, position: { x: snapToWorkflowGrid(position.x), y: snapToWorkflowGrid(position.y) } }
          : n,
      ),
    }));
  };

  const duplicateNode = (nodeId: string) => {
    const source = graph.nodes.find((n) => n.node_id === nodeId);
    if (!source) return;
    const base = createWorkflowNode(source.kind, graph.nodes, stageModels, {
      x: source.position.x,
      y: source.position.y + 192,
    });
    const duplicated: WorkflowNodeDto = {
      ...source,
      node_id: base.node_id,
      title: `${source.title} 副本`.slice(0, 80),
      model: { ...source.model },
      selected_source_node_ids: undefined,
      candidate_source_policy: source.candidate_source_policy === "explicit" ? "auto" : source.candidate_source_policy,
      rework_target_node_id: undefined,
      max_rework_rounds: undefined,
      position: base.position,
    };
    insertNode(duplicated);
  };

  const deleteNode = (nodeId: string) => {
    setGraph((prev) => ({
      ...prev,
      nodes: prev.nodes
        .filter((n) => n.node_id !== nodeId)
        .map((n) => {
          const nextSelected = n.selected_source_node_ids?.filter((sid) => sid !== nodeId);
          const clearRework = n.rework_target_node_id === nodeId;
          return {
            ...n,
            ...(n.selected_source_node_ids
              ? {
                  selected_source_node_ids: nextSelected && nextSelected.length > 0 ? nextSelected : undefined,
                  candidate_source_policy:
                    n.candidate_source_policy === "explicit" && (!nextSelected || nextSelected.length === 0)
                      ? "auto"
                      : n.candidate_source_policy,
                }
              : {}),
            ...(clearRework ? { rework_target_node_id: undefined, max_rework_rounds: undefined } : {}),
          };
        }),
      edges: prev.edges.filter((e) => e.source_node_id !== nodeId && e.target_node_id !== nodeId),
    }));
    if (selectedNodeId === nodeId) setSelectedNodeId(null);
  };

  const connectNodes = (sourceNodeId: string, targetNodeId: string) => {
    if (sourceNodeId === targetNodeId) return;
    const exists = graph.edges.some(
      (e) => e.source_node_id === sourceNodeId && e.target_node_id === targetNodeId,
    );
    if (exists) return;
    const edgeId = createWorkflowEdgeId(graph.edges);
    setGraph((prev) => ({
      ...prev,
      edges: [...prev.edges, { edge_id: edgeId, source_node_id: sourceNodeId, target_node_id: targetNodeId }],
    }));
    setSelectedEdgeId(edgeId);
    setSelectedNodeId(null);
  };

  const deleteEdge = (edgeId: string) => {
    setGraph((prev) => {
      const removed = prev.edges.find((e) => e.edge_id === edgeId);
      const nextEdges = prev.edges.filter((e) => e.edge_id !== edgeId);
      if (!removed) return { ...prev, edges: nextEdges };
      return {
        ...prev,
        edges: nextEdges,
        nodes: prev.nodes.map((n) => {
          if (n.node_id !== removed.target_node_id) return n;
          const nextSelected = n.selected_source_node_ids?.filter((sid) => sid !== removed.source_node_id);
          const clearRework = n.rework_target_node_id === removed.source_node_id;
          return {
            ...n,
            ...(n.selected_source_node_ids
              ? {
                  selected_source_node_ids: nextSelected && nextSelected.length > 0 ? nextSelected : undefined,
                  candidate_source_policy:
                    n.candidate_source_policy === "explicit" && (!nextSelected || nextSelected.length === 0)
                      ? "auto"
                      : n.candidate_source_policy,
                }
              : {}),
            ...(clearRework ? { rework_target_node_id: undefined, max_rework_rounds: undefined } : {}),
          };
        }),
      };
    });
    if (selectedEdgeId === edgeId) setSelectedEdgeId(null);
  };

  const applyTemplate = (templateId: WorkflowTemplateId) => {
    const nextGraph = createWorkflowFromTemplate(templateId, stageModels);
    setGraph(nextGraph);
    resetCanvas(revision => revision + 1);
    setSelectedNodeId(nextGraph.nodes[0]?.node_id ?? null);
    setSelectedEdgeId(null);
  };

  const templateMenuItems: PopupMenuItem[] = [
    ...WORKFLOW_TEMPLATES.map((tpl) => ({
      id: tpl.id,
      label: tpl.label,
      onSelect: () => applyTemplate(tpl.id),
    })),
    {
      id: "duplicate-as-new",
      label: "另存为新预设",
      onSelect: () => {
        setSaveAsNew(true);
        setNameDraft((cur) => (cur.endsWith("副本") ? cur : `${cur} 副本`.slice(0, 80)));
      },
    },
  ];

  const handleSave = async (asCopy = saveAsNew) => {
    const trimmedName = nameDraft.trim();
    if (!trimmedName || !validation.validForSave || isBusy) return;
    const derivedStages = deriveStageModelsFromWorkflow(graph, stageModels);
    const ok = await onSaveWorkflowPreset({
      preset_id: asCopy || isEditingBuiltIn ? undefined : activePreset?.preset_id,
      name: trimmedName,
      stage_models: derivedStages,
      workflow: graph,
    });
    if (ok) {
      onClose();
    }
  };

  return (
    <section className="wf-editor-shell" aria-label="工作流编辑器">
      {/* Editor Top Bar (56px) */}
      <div className="wf-editor-bar">
        <div className="wf-editor-bar-left">
          <button type="button" className="btn-ghost" onClick={onClose}>
            <NiceIcon icon={ChevronLeft} />
            <span>返回工坊</span>
          </button>

          <label htmlFor="wf-preset-name-input" className="visually-hidden">
            工作流预设名称
          </label>
          <input
            id="wf-preset-name-input"
            type="text"
            className="nice-input wf-name-input"
            maxLength={80}
            placeholder="工作流名称"
            value={nameDraft}
            onChange={(e) => setNameDraft(e.target.value)}
          />

          <PopupMenu
            triggerLabel="模板"
            triggerIcon={Layers}
            triggerClassName="btn-ghost"
            items={templateMenuItems}
            align="start"
          />
        </div>

        <div className="wf-editor-bar-center">
          {firstStructuralError ? (
            <button
              type="button"
              className="wf-status-error-btn"
              onClick={() => {
                if (firstStructuralError.edge_ids.length > 0) {
                  setSelectedEdgeId(firstStructuralError.edge_ids[0]);
                  setSelectedNodeId(null);
                } else if (firstStructuralError.node_ids.length > 0) {
                  setSelectedNodeId(firstStructuralError.node_ids[0]);
                  setSelectedEdgeId(null);
                }
              }}
            >
              <NiceIcon icon={AlertTriangle} />
              <span>{firstStructuralError.message}</span>
            </button>
          ) : activeAdvisory ? (
            <button
              type="button"
              className="wf-status-warn-btn"
              title={activeAdvisory.message}
              onClick={() => {
                if (activeAdvisory.node_ids.length > 0) {
                  setSelectedNodeId(activeAdvisory.node_ids[0]);
                  setSelectedEdgeId(null);
                }
                if (advisories.length > 1) {
                  setAdvisoryFocusIdx((idx) => (idx + 1) % advisories.length);
                }
              }}
            >
              <NiceIcon icon={AlertTriangle} />
              <span>
                {activeAdvisory.title}
                {advisories.length > 1 ? ` (${(advisoryFocusIdx % advisories.length) + 1}/${advisories.length})` : ""}
              </span>
            </button>
          ) : (
            <span className="text-muted tabular-nums">
              {graph.nodes.length === 0 ? "空白画布" : `${graph.nodes.length} 节点 · ${graph.edges.length} 连线`}
            </span>
          )}
        </div>

        <div className="wf-editor-bar-right">
          {!isEditingBuiltIn && !saveAsNew && (
            <button
              type="button"
              className="btn-ghost"
              disabled={!validation.validForSave || nameDraft.trim().length === 0 || isBusy}
              onClick={() => void handleSave(true)}
            >
              另存为
            </button>
          )}
          <button
            type="button"
            className="btn-primary-pill"
            disabled={!validation.validForSave || nameDraft.trim().length === 0 || isBusy}
            onClick={() => void handleSave(saveAsNew)}
          >
            {isBusy ? "保存中…" : "保存工作流"}
          </button>
        </div>
      </div>

      {/* Editor Save Error Alert (visible inside editor mode) */}
      {errorBanner && (
        <div className="wf-editor-alert">
          <div className="error-banner" role="alert">
            <strong className="mono">{errorBanner.code}</strong>: {errorBanner.message}
          </div>
        </div>
      )}

      {/* 3-Column Editor Workspace: Palette | Canvas | Inspector */}
      <div className="wf-editor-body">
        <aside className="wf-palette" aria-label="模块积木">
          <h2 className="sidebar-heading">节点库</h2>
          <div className="wf-palette-list">
            {WORKFLOW_NODE_META.map((item) => {
              const IconComp = NODE_KIND_ICON[item.kind];
              return (
                <button
                  key={item.kind}
                  type="button"
                  draggable
                  data-palette-kind={item.kind}
                  data-kind={item.kind}
                  className="wf-palette-item"
                  onDragStart={(e) => {
                    e.dataTransfer.setData("application/x-nice-node-kind", item.kind);
                    e.dataTransfer.effectAllowed = "copy";
                  }}
                  onClick={() => addNode(item.kind)}
                >
                  <NiceIcon icon={IconComp} />
                  <span>{item.label}</span>
                </button>
              );
            })}
          </div>
          <p className="palette-hint">点击添加，或拖入画布</p>
        </aside>

        <WorkflowCanvas
          key={canvasRevision}
          graph={graph}
          validation={validation}
          advisories={advisories}
          selectedNodeId={selectedNodeId}
          selectedEdgeId={selectedEdgeId}
          onSelectNode={setSelectedNodeId}
          onSelectEdge={setSelectedEdgeId}
          onArrange={() => setGraph(arrangeWorkflow)}
          onDropNewNode={addNode}
          onMoveNode={moveNode}
          onConnectNodes={connectNodes}
          onDuplicateNode={duplicateNode}
          onDeleteNode={deleteNode}
        />

        <NodeInspector
          graph={graph}
          catalog={catalog}
          scanningModels={scanningModels}
          onCheckModels={onCheckModels}
          validation={validation}
          advisories={advisories}
          selectedNodeId={selectedNodeId}
          selectedEdgeId={selectedEdgeId}
          onUpdateNode={updateNode}
          onDuplicateNode={duplicateNode}
          onDeleteNode={deleteNode}
          onConnectNodes={connectNodes}
          onDeleteEdge={deleteEdge}
          onSelectNode={setSelectedNodeId}
          onSelectEdge={setSelectedEdgeId}
        />
      </div>
    </section>
  );
}
