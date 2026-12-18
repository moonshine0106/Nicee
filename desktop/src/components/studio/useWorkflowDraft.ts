import { useRef, useState, type SetStateAction } from "react";
import type { WorkflowGraphDto } from "../../shared/types";
import { cloneWorkflowGraph } from "../../shared/workflowGraph";

interface Draft {
  graph: WorkflowGraphDto;
  selectedNodeId: string | null;
  selectedEdgeId: string | null;
  nameDraft: string;
  saveAsNew: boolean;
}

interface History {
  past: Draft[];
  current: Draft;
  future: Draft[];
  group?: object;
}

export function useWorkflowDraft(graph: WorkflowGraphDto, nameDraft: string, saveAsNew: boolean) {
  const [initial] = useState<Draft>(() => ({
    graph: cloneWorkflowGraph(graph), nameDraft, saveAsNew,
    selectedNodeId: graph.nodes[0]?.node_id ?? null, selectedEdgeId: null,
  }));
  const [history, setHistory] = useState<History>({ past: [], current: initial, future: [] });
  // Each text-field focus session or pointer drag contributes a single undo step.
  const textSession = useRef<{ field: EventTarget } | undefined>(undefined);
  function change(update: (draft: Draft) => Draft, group?: object) {
    setHistory(h => {
      const next = update(h.current);
      if (next.graph === h.current.graph && next.nameDraft === h.current.nameDraft &&
          next.saveAsNew === h.current.saveAsNew) return h;
      return {
        past: group && h.group === group ? h.past : [...h.past.slice(-49), h.current],
        current: next, future: [], group,
      };
    });
  }
  function setGraph(update: SetStateAction<WorkflowGraphDto>, group: object | undefined = textSession.current) {
    change(d => ({ ...d, graph: typeof update === "function" ? update(d.graph) : update }), group);
  }
  function select(selection: Partial<Pick<Draft, "selectedNodeId" | "selectedEdgeId">>) {
    setHistory(h => ({ ...h, current: { ...h.current, ...selection } }));
  }
  function step(redo: boolean) {
    setHistory(h => {
      const from = redo ? h.future : h.past;
      const current = from.at(-1);
      if (!current) return h;
      return redo
        ? { past: [...h.past, h.current], current, future: from.slice(0, -1) }
        : { past: from.slice(0, -1), current, future: [...h.future, h.current] };
    });
  }
  const current = history.current;
  return {
    ...current, setGraph, step,
    canUndo: !!history.past.length, canRedo: !!history.future.length,
    dirty: current.nameDraft !== initial.nameDraft || current.saveAsNew !== initial.saveAsNew ||
      current.graph !== initial.graph,
    setSelectedNodeId: (selectedNodeId: string | null) => select({ selectedNodeId }),
    setSelectedEdgeId: (selectedEdgeId: string | null) => select({ selectedEdgeId }),
    setNameDraft: (name: string) => change(d => ({ ...d, nameDraft: name }), textSession.current),
    asCopy: () => change(d => ({
      ...d, saveAsNew: true,
      nameDraft: d.nameDraft.endsWith("副本") ? d.nameDraft : d.nameDraft.slice(0, 77) + " 副本",
    })),
    beginTextEdit: (field: EventTarget) => {
      if (textSession.current?.field !== field) textSession.current = { field };
    },
    endTextEdit: () => { textSession.current = undefined; },
  };
}
