import { BUILTIN_PRESET_ID, type WorkflowPresetDraft } from "../../shared/types";
import { useEffect, useEffectEvent, useMemo, useState } from "react";
import { AlertTriangle, ChevronLeft, Edit, Layers, Redo, SidebarRight, Undo } from "reicon-react";
import type { ModelOption } from "../../state/missionState";
import type {
  BridgeErrorPayload,
  MissionPreset,
  StageId,
  StageModelSelection,
  WorkflowAdvisory,
  WorkflowValidationIssue,
  WorkflowGraphDto,
  WorkflowNodeDto,
  WorkflowNodeKind,
} from "../../shared/types";
import {
  analyzeWorkflowAdvisories,
  arrangeWorkflow,
  createWorkflowEdgeId,
  createWorkflowFromTemplate,
  createWorkflowNode,
  deriveStageModelsFromWorkflow,
  removeFromGraph,
  snapToWorkflowGrid,
  validateWorkflowGraph,
  WORKFLOW_NODE_META,
  WORKFLOW_TEMPLATES,
  type WorkflowTemplateId,
} from "../../shared/workflowGraph";
import { NiceIcon } from "../ui/NiceIcon";
import { PopupMenu, type PopupMenuItem } from "../ui/PopupMenu";
import { NODE_KIND_ICON } from "./nodeKinds";
import { NODE_HEIGHT, NODE_WIDTH, WorkflowCanvas } from "./WorkflowCanvas";
import { ModalDialog } from "../ui/ModalDialog";
import { useWorkflowDraft } from "./useWorkflowDraft";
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
  onSaveWorkflowPreset: (payload: WorkflowPresetDraft) => Promise<boolean>;
  onClose: () => void;
}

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
  const draft = useWorkflowDraft(initialGraph,
    isEditingBuiltIn ? `${activePreset?.name.split(" (")[0] ?? "自定义工作流"} 副本` : activePreset.name,
    isEditingBuiltIn);
  const { graph, setGraph, selectedNodeId, setSelectedNodeId, selectedEdgeId, setSelectedEdgeId,
    nameDraft, setNameDraft, saveAsNew } = draft;
  const [canvasRevision, resetCanvas] = useState(0);
  const [compact, setCompact] = useState(false);
  const [confirmLeave, setConfirmLeave] = useState(false);
  function step(redo: boolean) {
    if (isBusy || (redo ? !draft.canRedo : !draft.canUndo)) return;
    draft.step(redo);
    resetCanvas(r => r + 1);
  }
  const [advisoryFocusIdx, setAdvisoryFocusIdx] = useState(0);

  const validation = useMemo(() => validateWorkflowGraph(graph), [graph]);
  const advisories = useMemo(() => analyzeWorkflowAdvisories(graph), [graph]);
  const firstStructuralError = validation.issues.find((item) => item.code !== "EMPTY_GRAPH") ?? null;
  const activeAdvisory = advisories.length > 0 ? advisories[advisoryFocusIdx % advisories.length] : null;

  const problem = firstStructuralError ?? activeAdvisory;

  function focusProblem(item: WorkflowValidationIssue | WorkflowAdvisory, from: "bar" | "inspector") {
    if (from === "bar") setCompact(false);
    if ("edge_ids" in item && item.edge_ids.length) {
      setSelectedEdgeId(item.edge_ids[0]);
      setSelectedNodeId(null);
    } else if (item.node_ids.length) {
      setSelectedNodeId(item.node_ids[0]);
      setSelectedEdgeId(null);
    } else if (from === "inspector") {
      return;
    }
    resetCanvas(r => r + 1);
  }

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

  const moveNode = (nodeId: string, position: { x: number; y: number }, gesture: object) => {
    const x = snapToWorkflowGrid(position.x);
    const y = snapToWorkflowGrid(position.y);
    setGraph(prev => {
      const node = prev.nodes.find(n => n.node_id === nodeId);
      if (!node || (node.position.x === x && node.position.y === y)) return prev;
      return { ...prev, nodes: prev.nodes.map(n => n === node ? { ...n, position: { x, y } } : n) };
    }, gesture);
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
    setGraph(prev => removeFromGraph(prev, "node", nodeId));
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
    setGraph(prev => removeFromGraph(prev, "edge", edgeId));
    if (selectedEdgeId === edgeId) setSelectedEdgeId(null);
  };

  const applyTemplate = (templateId: WorkflowTemplateId) => {
    const nextGraph = createWorkflowFromTemplate(templateId, stageModels);
    const previous = graph.delivery_mode === "competition" ? undefined : graph.delivery_mode;
    setGraph({ ...nextGraph, delivery_mode: nextGraph.delivery_mode ?? previous, review_mode: graph.review_mode });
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
      onSelect: draft.asCopy,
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

  // Deletion and template changes can remove the focused element. Keep shortcuts
  // available on the document, leaving native typing history and modal dialogs alone.
  const onShortcut = useEffectEvent(step);
  useEffect(() => {
    function shortcut(event: KeyboardEvent) {
      if (event.defaultPrevented || event.isComposing || event.altKey || !(event.ctrlKey || event.metaKey) ||
          document.querySelector("dialog[open], :popover-open") ||
          (event.target instanceof Element && event.target.closest("input,textarea,select,[contenteditable]"))) return;
      const key = event.key.toLowerCase();
      if (key !== "z" && key !== "y") return;
      event.preventDefault();
      onShortcut(key === "y" || event.shiftKey);
    }
    window.addEventListener("keydown", shortcut);
    return () => window.removeEventListener("keydown", shortcut);
  }, []);

  return (
    <section className="wf-editor-shell" aria-label="工作流编辑器"
      onInputCapture={event => {
        if (event.target instanceof Element && event.target.matches('input[type="text"],textarea')) {
          draft.beginTextEdit(event.target);
        } else draft.endTextEdit();
      }}
      onClickCapture={event => {
        if (!(event.target as Element).matches('input[type="text"],textarea')) draft.endTextEdit();
      }}
      onBlurCapture={draft.endTextEdit}>
      <div className="wf-editor-bar">
        <div className="wf-editor-bar-left">
          <button type="button" className="btn-icon-only" aria-label="返回工坊" title="返回工坊" disabled={isBusy}
            onClick={() => draft.dirty ? setConfirmLeave(true) : onClose()}>
            <NiceIcon icon={ChevronLeft} />
          </button>
          <label className="wf-name">
            <input id="wf-preset-name-input" type="text" aria-label="工作流预设名称"
              className="nice-input wf-name-input" disabled={isBusy} maxLength={80} placeholder="工作流名称"
              value={nameDraft} onChange={e => setNameDraft(e.target.value)} />
            <NiceIcon icon={Edit} />
          </label>
          {draft.dirty && <span className="wf-dirty">未保存</span>}
        </div>

        <div className="wf-editor-bar-center">
          {problem ? (
            <button
              type="button"
              className={firstStructuralError ? "wf-status-error-btn" : "wf-status-warn-btn"}
              title={problem.message}
              onClick={() => {
                focusProblem(problem, "bar");
                if (!firstStructuralError && advisories.length > 1) {
                  setAdvisoryFocusIdx((idx) => (idx + 1) % advisories.length);
                }
              }}
            >
              <NiceIcon icon={AlertTriangle} />
              <span>
                {"title" in problem ? problem.title : problem.message}
                {!firstStructuralError && advisories.length > 1 ? ` (${(advisoryFocusIdx % advisories.length) + 1}/${advisories.length})` : ""}
              </span>
            </button>
          ) : (
            <span className="text-muted tabular-nums">
              {graph.nodes.length === 0 ? "空白画布" : `${graph.nodes.length} 节点 · ${graph.edges.length} 连线`}
            </span>
          )}
        </div>

        <div className="wf-editor-bar-right" inert={isBusy}>
          <select aria-label="交付方式" disabled={graph.delivery_mode === "competition"} title="通过验收和完整审阅后，由你确认合并" className="nice-select" value={graph.delivery_mode === "auto_merge" ? "confirm" : graph.delivery_mode ?? ""}
            onChange={e => setGraph({ ...graph, delivery_mode: (e.target.value || undefined) as WorkflowGraphDto["delivery_mode"] })}>
            {graph.delivery_mode === "competition" && <option value="competition">双方案 · 手动选一个合并</option>}
            <option value="">按工作流交付，合并前确认</option>
            <option value="confirm">审阅后确认合并</option>
            <option value="candidate">仅生成候选</option>
          </select>
          <PopupMenu
            triggerLabel="模板"
            triggerIcon={Layers}
            triggerClassName="btn-ghost"
            items={templateMenuItems}
            align="start"
          />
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

      <div className="wf-editor-body" data-compact={compact || !graph.nodes.length} inert={isBusy}>
        <div className="wf-stage">
          <div className="wf-palette" aria-label="画布工具" role="group">
            <div className="wf-undo">
              <button type="button" aria-label="撤销" title="撤销 (Ctrl+Z)" disabled={!draft.canUndo} onClick={() => step(false)}>
                <NiceIcon icon={Undo} />
              </button>
              <button type="button" aria-label="重做" title="重做 (Ctrl+Y)" disabled={!draft.canRedo} onClick={() => step(true)}>
                <NiceIcon icon={Redo} />
              </button>
            </div>
            <div className="wf-palette-list" role="group" aria-label="添加节点">
              {WORKFLOW_NODE_META.map((item) => {
                const IconComp = NODE_KIND_ICON[item.kind];
                return (
                  <button
                    key={item.kind}
                    type="button"
                    title={`添加${item.label}节点 · 可拖入画布`}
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
            {graph.nodes.length > 0 && (
              <button className="wf-toggle" type="button" title={compact ? "展开属性栏" : "收起属性栏"}
                aria-label="属性栏" aria-expanded={!compact} onClick={() => setCompact(!compact)}>
                <NiceIcon icon={SidebarRight} />
              </button>
            )}
          </div>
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
        </div>
        <NodeInspector
          key={`${canvasRevision}:${selectedNodeId ?? ""}:${selectedEdgeId ?? ""}`}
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
          onSelectNode={id => { setSelectedNodeId(id); resetCanvas(r => r + 1); }}
          onSelectProblem={item => focusProblem(item, "inspector")}
        />
      </div>
      <ModalDialog open={confirmLeave} className="wf-leave-dialog" labelledBy="wf-leave-title"
        onResolve={() => setConfirmLeave(false)}>
        <h2 id="wf-leave-title">放弃未保存的修改？</h2>
        <form method="dialog">
          <button type="submit" className="btn-primary-pill">继续编辑</button>
          <button type="button" className="btn-ghost is-danger" onClick={onClose}>放弃并返回</button>
        </form>
      </ModalDialog>
    </section>
  );
}
