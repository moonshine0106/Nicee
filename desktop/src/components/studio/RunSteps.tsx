import { useLayoutEffect, useRef } from "react";
import { Check, Clock } from "reicon-react";
import type { WorkflowNodeDto, WorkflowNodeRunDto } from "../../shared/types";
import { NiceIcon } from "../ui/NiceIcon";
import { RunDuration } from "./RunDuration";
import { runNodeStatusLabel } from "../../shared/runStatus";

interface RunStepsProps {
  nodes: WorkflowNodeDto[];
  runs: Map<string, WorkflowNodeRunDto>;
  selected?: string;
  live: boolean;
  onSelect: (id: string) => void;
}

export function RunSteps({ nodes, runs, selected, live, onSelect }: RunStepsProps) {
  const list = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    // Reveal a new current node without scrolling the entire task while the user reads.
    const rail = list.current;
    const item = rail?.querySelector<HTMLElement>('[aria-pressed="true"]');
    if (!rail || !item) return;
    const top = item.offsetTop;
    if (top < rail.scrollTop || top + item.offsetHeight > rail.scrollTop + rail.clientHeight) {
      rail.scrollTop = top;
    }
  }, [selected, nodes.length]);

  return (
    <div className="run-steps" role="group" aria-label="节点进度" ref={list}>
      {nodes.map((node, index) => {
        const run = runs.get(node.node_id);
        const status = run?.status ?? "pending";
        const model = run?.native_model || node.model.native_model || "未配置模型";
        const state = runNodeStatusLabel(status);
        return <button type="button" key={node.node_id} className="run-step" data-status={status}
          data-workflow-node-id={node.node_id} aria-pressed={selected === node.node_id}
          title={node.title + " · " + model + " · " + state} onClick={() => onSelect(node.node_id)}>
          <span className="step-mark" aria-hidden="true">
            {status === "completed" ? <NiceIcon icon={Check} />
              : status.startsWith("awaiting_") || status.startsWith("paused_") ? <NiceIcon icon={Clock} /> : index + 1}
          </span>
          <strong>{node.title}</strong>
          <span className="step-model">{model}</span>
          <span className="step-status">
            <span>{state}{run && run.attempt_no > 1 && " · 第 " + run.attempt_no + " 轮"}</span>
            {run?.started_at && (run.ended_at || (live && status === "running")) &&
              <RunDuration compact start={run.started_at} end={run.ended_at ?? undefined} />}
          </span>
        </button>;
      })}
    </div>
  );
}
