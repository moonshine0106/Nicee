import { useCallback, useEffect, useRef, useState } from "react";
import type { WorkflowNodeDto, WorkflowNodeRunDto } from "../../shared/types";
import { nodeOutputKey, readNodeOutput } from "../../state/nodeOutput";
import { runNodeStatusLabel, runNodeVerdictLabel, runStatusDotClass } from "../../shared/runStatus";

type Run = WorkflowNodeRunDto;
type Outputs = ReturnType<typeof useNodeOutputs>;

export function useNodeOutputs(missionHandle: string, selectedRun: Run | null) {
  const [fullOutputsByKey, setFullOutputsByKey] = useState<
    Record<string, { text: string; loading: boolean; error?: string }>
  >({});
  const mounted = useRef(false);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const pendingOutputs = useRef(new Set<string>());
  const loadFullNodeOutput = useCallback(
    async (run: WorkflowNodeRunDto) => {
      const key = nodeOutputKey(run);
      if (pendingOutputs.current.has(key)) return;
      pendingOutputs.current.add(key);
      setFullOutputsByKey(cur => ({ ...cur, [key]: { text: "", loading: true } }));
      try {
        const getPage = window.niceDesktop?.getWorkflowNodeOutput;
        if (!getPage) throw new Error("当前环境不支持按节点拉取完整输出。");
        const text = await readNodeOutput(getPage, missionHandle, run);
        if (mounted.current) setFullOutputsByKey(cur => ({ ...cur, [key]: { text, loading: false } }));
      } catch (cause) {
        const error = cause instanceof Error ? cause.message : "加载完整输出失败";
        if (mounted.current) setFullOutputsByKey(cur => ({ ...cur, [key]: { text: "", loading: false, error } }));
      } finally {
        pendingOutputs.current.delete(key);
      }
    },
    [missionHandle],
  );

  const selectedLoaded = selectedRun?.output_truncated ? fullOutputsByKey[nodeOutputKey(selectedRun)] : undefined;
  useEffect(() => {
    if (!selectedRun?.output_truncated || selectedLoaded) return;
    if (["running", "pending", "ready"].includes(selectedRun.status)) return;
    void loadFullNodeOutput(selectedRun);
  }, [selectedRun, selectedLoaded, loadFullNodeOutput]);

  return {
    get: (run?: Run) => run?.output_truncated ? fullOutputsByKey[nodeOutputKey(run)] : undefined,
    load: loadFullNodeOutput,
  };
}

function LoadOutput({ run, outputs }: { run: Run; outputs: Outputs }) {
  const state = outputs.get(run);
  if (!run.output_truncated || state?.text) return null;
  return <button type="button" className="btn-inline-link" disabled={state?.loading} onClick={() => void outputs.load(run)}>
    {state?.loading ? "加载中…" : `加载完整正文 (${run.output_char_count ?? "?"} 字)`}
  </button>;
}

export function NodeOutput({ id, run, review, outputs }: { id: string; run: Run; review: boolean; outputs: Outputs }) {
  const loaded = outputs.get(run);
  const text = loaded?.text || run.output_text;
  const content = <pre className="wf-run-output mono">{text}</pre>;
  return <div className="wf-run-block wf-run-inspector-output" id={id}>
    <div className="wf-source-head">
      <span className="wf-field-label">输出结果</span>
      <LoadOutput run={run} outputs={outputs} />
    </div>
    {loaded?.error && <p className="wf-run-error-text">{loaded.error}</p>}
    {!text ? <p className="text-muted">
      {run.status === "running" ? "节点执行中…" : run.status === "ready" ? "排队等待调度槽位…" : "暂无输出"}
    </p> : review ? <details className="run-sources" key={run.id}><summary>审阅原文</summary>{content}</details> : content}
  </div>;
}

export function TerminalOutputs({ nodes, runs, outputs }: {
  nodes: WorkflowNodeDto[]; runs: Map<string, Run>; outputs: Outputs;
}) {
  return <div className="wf-terminals-grid" aria-label="末端输出并列视图">
    {nodes.map(node => {
      const run = runs.get(node.node_id);
      const verdict = runNodeVerdictLabel(run?.review_verdict);
      const loaded = outputs.get(run);
      const status = run?.status ?? "pending";
      return <article className="wf-terminal-col" key={node.node_id}>
        <div className="wf-terminal-col-head">
          <div className="wf-inspector-kind">
            <span className={runStatusDotClass(status)} aria-hidden="true" />
            <h3>{node.title}</h3>
          </div>
          <span className="text-muted">{runNodeStatusLabel(status)}{verdict && ` · ${verdict}`}</span>
        </div>
        <div className="wf-run-node-sub tabular-nums">
          <span className="mono">{node.model.native_model}</span>
          <span className="text-muted">{node.model.reasoning_level}</span>
          {run && <LoadOutput run={run} outputs={outputs} />}
        </div>
        {loaded?.error && <p className="wf-run-error-text">{loaded.error}</p>}
        {run?.error_message && <p className="wf-run-error-text">{run.error_message}</p>}
        <pre className="wf-run-output mono">
          {loaded?.text || run?.output_text || (status === "running" ? "节点执行中…" : "暂无输出")}
        </pre>
      </article>;
    })}
  </div>;
}
