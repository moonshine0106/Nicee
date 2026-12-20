import { Edit, Layers, ShieldCheck, TerminalSquare } from "reicon-react";
import type { WorkflowNodeKind } from "../../shared/types";
import { WORKFLOW_NODE_META } from "../../shared/workflowGraph";

export const NODE_KIND_ICON = { plan: Edit, execute: TerminalSquare, review: ShieldCheck, summarize: Layers };
export const NODE_KIND_LABEL = Object.fromEntries(WORKFLOW_NODE_META.map(({ kind, label }) => [kind, label])) as Record<WorkflowNodeKind, string>;
