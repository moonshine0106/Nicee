import { useId, useState } from "react";
import { AlertTriangle, ArrowLeft, ArrowRight, Copy, Trash, X } from "reicon-react";
import type { ModelOption } from "../../state/missionState";
import type {
  CandidateSourcePolicy,
  ExecuteNodeMode,
  GatePolicy,
  ModelProvider,
  ReviewNodeTarget,
  WorkflowAdvisory,
  WorkflowEdgeDto,
  WorkflowGraphDto,
  WorkflowNodeDto,
  WorkflowValidationResult,
} from "../../shared/types";
import { firstModelForProvider, modelChoices, providerChoiceLabel } from "../../shared/providerModels";
import { MODEL_ID_RE, ACTIVE_PROVIDERS } from "../../shared/types";
import { NiceIcon } from "../ui/NiceIcon";
import { NODE_KIND_ICON, NODE_KIND_LABEL } from "./WorkflowCanvas";

const REASONING_FALLBACK = ["low", "medium", "high", "xhigh"];

interface NodeInspectorProps {
  graph: WorkflowGraphDto;
  catalog: ModelOption[];
  scanningModels: boolean;
  onCheckModels: () => void;
  validation: WorkflowValidationResult;
  advisories?: WorkflowAdvisory[];
  selectedNodeId: string | null;
  selectedEdgeId: string | null;
  onUpdateNode: (nodeId: string, updater: (node: WorkflowNodeDto) => WorkflowNodeDto) => void;
  onDuplicateNode: (nodeId: string) => void;
  onDeleteNode: (nodeId: string) => void;
  onConnectNodes: (sourceNodeId: string, targetNodeId: string) => void;
  onDeleteEdge: (edgeId: string) => void;
  onSelectNode: (nodeId: string | null) => void;
  onSelectEdge: (edgeId: string | null) => void;
}

export function NodeInspector({
  graph,
  catalog,
  scanningModels,
  onCheckModels,
  validation,
  advisories = [],
  selectedNodeId,
  selectedEdgeId,
  onUpdateNode,
  onDuplicateNode,
  onDeleteNode,
  onConnectNodes,
  onDeleteEdge,
  onSelectNode,
  onSelectEdge,
}: NodeInspectorProps) {
  const baseId = useId();
  const [connectTargetId, setConnectTargetId] = useState("");
  const [customInvalid, setCustomInvalid] = useState(false);

  const selectedNode = selectedNodeId ? graph.nodes.find((n) => n.node_id === selectedNodeId) ?? null : null;
  const selectedEdge: WorkflowEdgeDto | null = selectedEdgeId
    ? graph.edges.find((e) => e.edge_id === selectedEdgeId) ?? null
    : null;
  const nodeById = new Map(graph.nodes.map((n) => [n.node_id, n]));

  if (selectedNode) {
    const providerCatalog = modelChoices(catalog, selectedNode.model);
    const matchedEntry = providerCatalog.find((entry) => entry.native_model === selectedNode.model.native_model);
    const reasoningOptions = matchedEntry?.supported_reasoning_levels ?? REASONING_FALLBACK;
    const isCustom =
      Boolean(selectedNode.model.is_custom) ||
      (selectedNode.model.native_model !== "" && !matchedEntry);

    const incomingEdges = graph.edges.filter((e) => e.target_node_id === selectedNode.node_id);
    const outgoingEdges = graph.edges.filter((e) => e.source_node_id === selectedNode.node_id);
    const existingTargets = new Set(outgoingEdges.map((e) => e.target_node_id));
    const connectableTargets = graph.nodes.filter(
      (n) => n.node_id !== selectedNode.node_id && !existingTargets.has(n.node_id),
    );
    const nodeIssues = validation.issues.filter((issue) => issue.node_ids.includes(selectedNode.node_id));
    const nodeAdvisories = advisories.filter((adv) => adv.node_ids.includes(selectedNode.node_id));
    const KindIcon = NODE_KIND_ICON[selectedNode.kind];

    return (
      <aside className="wf-inspector" aria-label="节点属性" data-kind={selectedNode.kind}>
        <div className="wf-inspector-head">
          <div className="wf-inspector-kind">
            <NiceIcon icon={KindIcon} />
            <h2>{NODE_KIND_LABEL[selectedNode.kind]}节点</h2>
          </div>
          <div className="wf-inspector-head-actions">
            <button
              type="button"
              className="btn-icon-only"
              aria-label="复制节点" title="复制节点"
              onClick={() => onDuplicateNode(selectedNode.node_id)}
            >
              <NiceIcon icon={Copy} />
            </button>
            <button
              type="button"
              className="btn-icon-only is-danger"
              aria-label="删除节点" title="删除节点"
              onClick={() => onDeleteNode(selectedNode.node_id)}
            >
              <NiceIcon icon={Trash} />
            </button>
          </div>
        </div>

        {(nodeIssues.length > 0 || nodeAdvisories.length > 0) && (
          <div className="wf-issue-list">
            {nodeIssues.map((issue, idx) => (
              <div className="error-banner" key={`${issue.code}-${idx}`}>
                {issue.message}
              </div>
            ))}
            {nodeAdvisories.map((adv, idx) => (
              <div className="warning-banner wf-advisory-banner" role="status" key={`${adv.code}-${idx}`}>
                <div className="wf-advisory-head">
                  <NiceIcon icon={AlertTriangle} />
                  <strong>{adv.title}</strong>
                </div>
                <p className="wf-advisory-body">{adv.message}</p>
              </div>
            ))}
          </div>
        )}

        <div className="wf-inspector-field">
          <label htmlFor={`${baseId}-title`} className="wf-field-label">
            名称
          </label>
          <input
            id={`${baseId}-title`}
            type="text"
            className="nice-input"
            maxLength={80}
            value={selectedNode.title}
            onChange={(e) => {
              const title = e.target.value;
              onUpdateNode(selectedNode.node_id, (node) => ({ ...node, title }));
            }}
          />
        </div>

        <div className="wf-inspector-field">
          <div className="field-pair">
            <label htmlFor={`${baseId}-provider`} className="wf-field-label">供应商</label>
            <label htmlFor={`${baseId}-reasoning`} className="wf-field-label">推理档位</label>
            <select
              id={`${baseId}-provider`}
              className="nice-select"
              value={selectedNode.model.provider}
              disabled={scanningModels}
              onFocus={onCheckModels}
              onChange={(e) => {
                const provider = e.target.value as ModelProvider;
                const first = firstModelForProvider(catalog, provider);
                setCustomInvalid(false);
                onUpdateNode(selectedNode.node_id, (node) => ({
                  ...node,
                  model: {
                    provider,
                    native_model: first?.native_model ?? "",
                    reasoning_level: first?.supported_reasoning_levels[0] ?? "medium",
                    is_custom: !first,
                  },
                }));
              }}
            >
              {ACTIVE_PROVIDERS.map(p => <option key={p} value={p}>{providerChoiceLabel(catalog, p)}</option>)}
            </select>

            <select
              id={`${baseId}-reasoning`}
              className="nice-select"
              value={selectedNode.model.reasoning_level}
              onChange={(e) => {
                const reasoning_level = e.target.value;
                onUpdateNode(selectedNode.node_id, (node) => ({
                  ...node,
                  model: { ...node.model, reasoning_level },
                }));
              }}
            >
              {reasoningOptions.map((lvl) => (
                <option key={lvl} value={lvl}>
                  {lvl}
                </option>
              ))}
            </select>
          </div>

        </div>
        <div className="wf-inspector-field">
          <label htmlFor={`${baseId}-model`} className="wf-field-label">
            {scanningModels ? "正在获取可用模型…" : "模型"}
          </label>
          <select
            id={`${baseId}-model`}
            className="nice-select"
            title={selectedNode.model.native_model}
            value={isCustom ? "__custom__" : selectedNode.model.native_model}
            onChange={(e) => {
              const val = e.target.value;
              if (val === "__custom__") {
                onUpdateNode(selectedNode.node_id, (node) => ({
                  ...node,
                  model: {
                    ...node.model,
                    native_model: node.model.is_custom ? node.model.native_model : "",
                    is_custom: true,
                  },
                }));
                return;
              }
              const entry = catalog.find(
                (item) => item.provider === selectedNode.model.provider && item.native_model === val,
              );
              const levels = entry?.supported_reasoning_levels ?? REASONING_FALLBACK;
              const reasoning = levels.includes(selectedNode.model.reasoning_level)
                ? selectedNode.model.reasoning_level
                : levels[0];
              setCustomInvalid(false);
              onUpdateNode(selectedNode.node_id, (node) => ({
                ...node,
                model: { ...node.model, native_model: val, reasoning_level: reasoning, is_custom: false },
              }));
            }}
          >
            {providerCatalog.map((entry) => (
              <option key={entry.native_model} value={entry.native_model} disabled={!entry.available}>
                {entry.label}
              </option>
            ))}
            <option value="__custom__">自定义模型…</option>
          </select>

          {isCustom && (
            <>
              <input
                type="text"
                className="nice-input mono"
                placeholder="输入模型 ID" aria-label="自定义模型 ID"
                spellCheck={false}
                value={selectedNode.model.native_model}
                aria-invalid={customInvalid ? "true" : "false"}
                onChange={(e) => {
                  const val = e.target.value;
                  if (customInvalid && MODEL_ID_RE.test(val)) setCustomInvalid(false);
                  onUpdateNode(selectedNode.node_id, (node) => ({
                    ...node,
                    model: { ...node.model, native_model: val, is_custom: true },
                  }));
                }}
                onBlur={() => setCustomInvalid(!MODEL_ID_RE.test(selectedNode.model.native_model))}
              />
              {customInvalid && <span className="field-error-text">仅允许 1-80 位字母、数字或 . _ : / -</span>}
            </>
          )}
        </div>

        {selectedNode.kind === "execute" && (
          <div className="wf-inspector-field">
            <span className="wf-field-label">执行方式</span>
            <div className="wf-segmented" role="group" aria-label="执行方式">
              {(
                [
                  { id: "modify_code", label: "修改代码" },
                  { id: "answer", label: "回答问题" },
                ] as Array<{ id: ExecuteNodeMode; label: string }>
              ).map((opt) => (
                <button
                  key={opt.id}
                  type="button"
                  aria-pressed={(selectedNode.execution_mode ?? "modify_code") === opt.id}
                  className="wf-segmented-btn"
                  onClick={() =>
                    onUpdateNode(selectedNode.node_id, (node) => ({
                      ...node,
                      execution_mode: opt.id,
                      ...(opt.id === "answer"
                        ? {
                            candidate_source_policy: undefined,
                            selected_source_node_ids: undefined,
                            gate_policy: undefined,
                          }
                        : {}),
                    }))
                  }
                >
                  {opt.label}
                </button>
              ))}
            </div>
          </div>
        )}

        {selectedNode.kind === "execute" &&
          (selectedNode.execution_mode ?? "modify_code") === "modify_code" &&
          incomingEdges.length > 0 && (
            <div className="wf-inspector-field">
              <label htmlFor={`${baseId}-cand-source`} className="wf-field-label">
                代码候选来源
              </label>
              <select
                id={`${baseId}-cand-source`}
                className="nice-select"
                value={selectedNode.candidate_source_policy ?? "auto"}
                onChange={(e) => {
                  const policy = e.target.value as CandidateSourcePolicy;
                  onUpdateNode(selectedNode.node_id, (node) => ({
                    ...node,
                    candidate_source_policy: policy,
                    selected_source_node_ids:
                      policy === "explicit"
                        ? node.selected_source_node_ids && node.selected_source_node_ids.length > 0
                          ? node.selected_source_node_ids
                          : [incomingEdges[0].source_node_id]
                        : undefined,
                  }));
                }}
              >
                <option value="auto">自动接力上游候选</option>
                <option value="base">全新从基线分叉</option>
                <option value="explicit">指定上游候选</option>
              </select>

              {selectedNode.candidate_source_policy === "explicit" && (
                <div className="wf-source-check-list" role="group" aria-label="指定上游候选节点">
                  {incomingEdges.map((edge) => {
                    const checked = (selectedNode.selected_source_node_ids ?? []).includes(edge.source_node_id);
                    const upTitle = nodeById.get(edge.source_node_id)?.title ?? edge.source_node_id;
                    return (
                      <label className="wf-source-check-item" key={edge.edge_id}>
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={(e) => {
                            const nextChecked = e.target.checked;
                            onUpdateNode(selectedNode.node_id, (node) => {
                              const prev = node.selected_source_node_ids ?? [];
                              const nextIds = nextChecked
                                ? Array.from(new Set([...prev, edge.source_node_id]))
                                : prev.filter((id) => id !== edge.source_node_id);
                              return { ...node, selected_source_node_ids: nextIds };
                            });
                          }}
                        />
                        <span>{upTitle}</span>
                      </label>
                    );
                  })}
                </div>
              )}
            </div>
          )}

        {selectedNode.kind === "execute" &&
          (selectedNode.execution_mode ?? "modify_code") === "modify_code" && (
            <div className="wf-inspector-field">
              <span className="wf-field-label">门禁执行策略</span>
              <div className="wf-segmented" role="group" aria-label="门禁执行策略">
                {(
                  [
                    { id: "run", label: "立即运行门禁" },
                    { id: "defer", label: "暂缓门禁" },
                  ] as Array<{ id: GatePolicy; label: string }>
                ).map((opt) => (
                  <button
                    key={opt.id}
                    type="button"
                    aria-pressed={(selectedNode.gate_policy ?? "run") === opt.id}
                    className="wf-segmented-btn"
                    onClick={() =>
                      onUpdateNode(selectedNode.node_id, (node) => ({
                        ...node,
                        gate_policy: opt.id === "run" ? undefined : "defer",
                      }))
                    }
                  >
                    {opt.label}
                  </button>
                ))}
              </div>
              {selectedNode.gate_policy === "defer" && (
                <p className="wf-field-hint">
                  本节点提交候选时暂不跑全局门禁，适合前后端并行分支把全量门禁留给下游联调整合节点统一校验；合并前仍强制要求全部门禁通过。
                </p>
              )}
            </div>
          )}

        {selectedNode.kind === "review" && (
          <>
            <div className="wf-inspector-field">
              <label htmlFor={`${baseId}-review-target`} className="wf-field-label">
                审阅对象
              </label>
              <select
                id={`${baseId}-review-target`}
                className="nice-select"
                value={selectedNode.review_target ?? "auto"}
                onChange={(e) => {
                  const review_target = e.target.value as ReviewNodeTarget;
                  onUpdateNode(selectedNode.node_id, (node) => ({ ...node, review_target }));
                }}
              >
                <option value="auto">自动匹配上游</option>
                <option value="plan">设计方案</option>
                <option value="candidate_diff">候选改动</option>
                <option value="review_feedback">上游审阅意见</option>
              </select>
            </div>

            {incomingEdges.length > 0 && (
              <div className="wf-inspector-field">
                <label htmlFor={`${baseId}-rework-target`} className="wf-field-label">
                  打回时自动重做
                </label>
                <select
                  id={`${baseId}-rework-target`}
                  className="nice-select"
                  value={selectedNode.auto_rework === false ? ":off" : selectedNode.rework_target_node_id ?? ""}
                  onChange={(e) => {
                    const disabled = e.target.value === ":off";
                    const targetId = disabled ? "" : e.target.value;
                    onUpdateNode(selectedNode.node_id, (node) => ({
                      ...node,
                      auto_rework: disabled ? false : undefined,
                      rework_target_node_id: targetId || undefined,
                      max_rework_rounds: targetId ? (node.max_rework_rounds ?? 2) : undefined,
                    }));
                  }}
                >
                  <option value="">沿用流程默认设置</option>
                  <option value=":off">关闭自动重做</option>
                  {incomingEdges.map((edge) => {
                    const upTitle = nodeById.get(edge.source_node_id)?.title ?? edge.source_node_id;
                    return (
                      <option key={edge.edge_id} value={edge.source_node_id}>
                        打回重做：{upTitle}
                      </option>
                    );
                  })}
                </select>
                {selectedNode.rework_target_node_id && (
                  <div className="wf-rework-rounds-row">
                    <label htmlFor={`${baseId}-rework-rounds`} className="wf-field-label">
                      最多自动重做轮数
                    </label>
                    <select
                      id={`${baseId}-rework-rounds`}
                      className="nice-select"
                      value={String(selectedNode.max_rework_rounds ?? 2)}
                      onChange={(e) => {
                        const rounds = Number(e.target.value);
                        onUpdateNode(selectedNode.node_id, (node) => ({
                          ...node,
                          max_rework_rounds: Number.isInteger(rounds) ? rounds : 2,
                        }));
                      }}
                    >
                      {[1, 2, 3, 4, 5].map((n) => (
                        <option key={n} value={String(n)}>
                          {n} 轮
                        </option>
                      ))}
                    </select>
                  </div>
                )}
              </div>
            )}
          </>
        )}

        <div className="wf-inspector-field">
          <label htmlFor={`${baseId}-pause-complete`} className="wf-checkpoint">
            <input
              id={`${baseId}-pause-complete`}
              type="checkbox"
              checked={Boolean(selectedNode.pause_after_complete)}
              onChange={(e) => {
                const checked = e.target.checked;
                onUpdateNode(selectedNode.node_id, (node) => ({
                  ...node,
                  pause_after_complete: checked ? true : undefined,
                }));
              }}
            />
            <span>完成后等待人工确认</span>
          </label>
        </div>

        <div className="wf-inspector-field">
          <label htmlFor={`${baseId}-instructions`} className="wf-field-label">
            任务说明
          </label>
          <textarea
            id={`${baseId}-instructions`}
            className="nice-textarea"
            rows={3}
            maxLength={2000}
            placeholder="补充该模块的关注重点"
            value={selectedNode.instructions}
            onChange={(e) => {
              const instructions = e.target.value;
              onUpdateNode(selectedNode.node_id, (node) => ({ ...node, instructions }));
            }}
          />
        </div>

        <div className="wf-inspector-field">
          <span className="wf-field-label">上下游连线</span>
          {[...incomingEdges, ...outgoingEdges].map(edge => {
            const upstream = edge.target_node_id === selectedNode.node_id;
            const id = upstream ? edge.source_node_id : edge.target_node_id;
            const name = nodeById.get(id)?.title || id;
            return (
              <div className="wf-edge-chip" key={edge.edge_id}>
                <button type="button" title={name} className="wf-neighbor" onClick={() => onSelectNode(id)}>
                  <NiceIcon icon={upstream ? ArrowLeft : ArrowRight} />
                  <span>{upstream ? "上游" : "下游"}</span>
                  <strong>{name}</strong>
                </button>
                <button type="button" className="btn-icon-only is-danger" title="断开连线"
                  aria-label={`断开与${name}的连线`} onClick={() => onDeleteEdge(edge.edge_id)}>
                  <NiceIcon icon={X} />
                </button>
              </div>
            );
          })}
          {connectableTargets.length > 0 && (
            <div className="wf-connect-row">
              <label htmlFor={`${baseId}-connect`} className="visually-hidden">
                连接到下游节点
              </label>
              <select
                id={`${baseId}-connect`}
                className="nice-select"
                value={connectTargetId}
                onChange={(e) => {
                  const target = e.target.value;
                  if (target) {
                    onConnectNodes(selectedNode.node_id, target);
                    setConnectTargetId("");
                  }
                }}
              >
                <option value="">连接到节点…</option>
                {connectableTargets.map((n) => (
                  <option key={n.node_id} value={n.node_id}>
                    {n.title}
                  </option>
                ))}
              </select>
            </div>
          )}
        </div>
      </aside>
    );
  }

  if (selectedEdge) {
    const srcTitle = nodeById.get(selectedEdge.source_node_id)?.title ?? selectedEdge.source_node_id;
    const dstTitle = nodeById.get(selectedEdge.target_node_id)?.title ?? selectedEdge.target_node_id;
    const edgeIssues = validation.issues.filter((issue) => issue.edge_ids.includes(selectedEdge.edge_id));

    return (
      <aside className="wf-inspector" aria-label="连线属性">
        <div className="wf-inspector-head">
          <h2>连线</h2>
        </div>

        <p className="wf-edge-summary">
          {srcTitle} → {dstTitle}
        </p>

        {edgeIssues.map((issue, idx) => (
          <div className="error-banner" key={`${issue.code}-${idx}`}>
            {issue.message}
          </div>
        ))}

        <button type="button" className="btn-ghost is-danger" onClick={() => onDeleteEdge(selectedEdge.edge_id)}>
          <NiceIcon icon={Trash} />
          <span>断开连线</span>
        </button>
      </aside>
    );
  }

  const actionableIssues = validation.issues.filter((i) => i.code !== "EMPTY_GRAPH");

  return (
    <aside className="wf-inspector" aria-label="画布概览">
      <div className="wf-inspector-head">
        <h2>画布</h2>
        <span className="text-muted tabular-nums">
          {graph.nodes.length} 节点 · {graph.edges.length} 连线
        </span>
      </div>

      {(actionableIssues.length > 0 || advisories.length > 0) && (
        <div className="wf-issue-list">
          {actionableIssues.map((issue, idx) => (
            <button
              key={`${issue.code}-${idx}`}
              type="button"
              className="wf-issue-item"
              onClick={() => {
                if (issue.edge_ids.length > 0) {
                  onSelectEdge(issue.edge_ids[0]);
                  onSelectNode(null);
                } else if (issue.node_ids.length > 0) {
                  onSelectNode(issue.node_ids[0]);
                  onSelectEdge(null);
                }
              }}
            >
              <NiceIcon icon={AlertTriangle} />
              <span>{issue.message}</span>
            </button>
          ))}
          {advisories.map((adv, idx) => (
            <button
              key={`${adv.code}-${idx}`}
              type="button"
              className="wf-issue-item is-warning"
              title={adv.message}
              onClick={() => {
                if (adv.node_ids.length > 0) {
                  onSelectNode(adv.node_ids[0]);
                  onSelectEdge(null);
                }
              }}
            >
              <NiceIcon icon={AlertTriangle} />
              <span>{adv.title}</span>
            </button>
          ))}
        </div>
      )}
      <div className="wf-outline">
        {graph.nodes.map(node => (
          <button key={node.node_id} type="button" title={node.title} onClick={() => onSelectNode(node.node_id)}>
            <NiceIcon icon={NODE_KIND_ICON[node.kind]} />
            <span>{node.title || NODE_KIND_LABEL[node.kind] + "节点"}</span>
          </button>
        ))}
      </div>
    </aside>
  );
}
