import { useMemo, useRef, useState } from "react";
import { ArrowRight, ChevronDown, FolderOpen, Nodes, Play, ShieldCheck, Sliders } from "reicon-react";
import type { ModelProvider, StageId, StageModelSelection } from "../../shared/types";
import { firstModelForProvider, missingModel, suggestModel, modelChoices, providerChoiceLabel } from "../../shared/providerModels";
import { MODEL_ID_RE, ACTIVE_PROVIDERS, providerLabel } from "../../shared/types";
import { analyzeWorkflowAdvisories, isStandardFourStageGraph } from "../../shared/workflowGraph";
import { draftTestSettings, type MissionStudioState, type ModelOption } from "../../state/missionState";
import { NiceIcon } from "../ui/NiceIcon";
import { NODE_KIND_ICON } from "./WorkflowCanvas";
import { GateCommandEditor } from "./GateCommandEditor";
import { RouteComparison } from "./RouteComparison";
import { ROUTE_NAMES, routeReason } from "./routeLaneGuide";

export const STAGE_META: Array<{ id: StageId; step: string; label: string }> = [
  { id: "plan", step: "1", label: "需求规划" },
  { id: "plan_review", step: "2", label: "方案审阅" },
  { id: "implement", step: "3", label: "实现与门禁" },
  { id: "code_review", step: "4", label: "核验与合并" },
];

const REASONING_FALLBACK = ["low", "medium", "high", "xhigh"];

interface StudioComposerProps {
  baseId: string;
  studio: MissionStudioState;
  catalog: ModelOption[];
  isBusy: boolean;
  canLaunch: boolean;
  phaseBRunnable: boolean;
  phaseBReason: string | null;
  onApplySuggestedModels: () => void;
  onStageModelChange: (stageId: StageId, selection: StageModelSelection) => void;
  onOpenWorkflowEditor: () => void;
  onCheckModels: () => void;
  onGoalChange: (goal: string) => void;
  onPauseAfterPlanChange: (checked: boolean) => void;
  onStrictGatesChange: (strict: boolean) => void;
  onGateCommandsChange: (commands: string[][]) => void;
  onPreviewWorkflowRoute?: () => Promise<void>;
  onGenerateWorkflowDag?: () => Promise<void>;
  onLaunchMission: () => Promise<void>;
  onBindWorkspace: (mode: "open" | "create") => Promise<void>;
}

const RISK_LEVEL_LABEL: Record<string, string> = {
  low: "低风险",
  medium: "中风险",
  high: "高风险",
};

export function StudioComposer({
  baseId,
  studio,
  catalog,
  isBusy,
  canLaunch,
  phaseBRunnable,
  phaseBReason,
  onApplySuggestedModels,
  onStageModelChange,
  onOpenWorkflowEditor,
  onCheckModels,
  onGoalChange,
  onPauseAfterPlanChange,
  onStrictGatesChange,
  onGateCommandsChange,
  onPreviewWorkflowRoute,
  onGenerateWorkflowDag,
  onLaunchMission,
  onBindWorkspace,
}: StudioComposerProps) {
  const [customInvalidStages, setCustomInvalidStages] = useState<Partial<Record<StageId, boolean>>>({});
  const isStandardGraph = isStandardFourStageGraph(studio.activeWorkflow);
  const options = useRef<HTMLDetailsElement>(null);
  const autoRoute = studio.workflowSource === "manual" && !studio.hasCustomWorkflowConfig;
  const commandCount = draftTestSettings(studio.gateCommands).gate_commands.length;
  const gateLabel = commandCount ? `手动测试 · ${commandCount} 条` : "自动测试";
  const revealOptions = (selector: string) => {
    if (!options.current) return;
    options.current.open = true;
    const field = options.current.querySelector<HTMLElement>(selector);
    field?.focus({ preventScroll: true });
    field?.scrollIntoView({ block: "center" });
  };
  const fourStageDeferredGates =
    isStandardGraph &&
    studio.activeWorkflow.nodes.some(
      (n) => n.node_id === "node_implement" && n.gate_policy === "defer",
    );
  const workflowAdvisories = useMemo(
    () => analyzeWorkflowAdvisories(studio.activeWorkflow),
    [studio.activeWorkflow],
  );

  const replacements = !studio.workspace || studio.workspace.discovery_pending || studio.workflowSource !== "manual" ? [] :
    studio.activeWorkflow.nodes.filter(n => missingModel(catalog, n.model)).map(n => ({
      node: n, suggested: suggestModel(catalog, n.model, n.kind === "review"),
    }));
  const handleProviderChange = (stageId: StageId, provider: ModelProvider) => {
    const firstMatch = firstModelForProvider(catalog, provider);
    const nextModel = firstMatch?.native_model ?? "";
    const nextReason = firstMatch?.supported_reasoning_levels[0] ?? "medium";
    setCustomInvalidStages((prev) => ({ ...prev, [stageId]: false }));
    onStageModelChange(stageId, {
      provider,
      native_model: nextModel,
      reasoning_level: nextReason,
      is_custom: !firstMatch,
    });
  };

  const handleModelSelectChange = (stageId: StageId, current: StageModelSelection, value: string) => {
    if (value === "__custom__") {
      onStageModelChange(stageId, {
        ...current,
        native_model: current.is_custom ? current.native_model : "",
        is_custom: true,
      });
      return;
    }
    const entry = catalog.find((item) => item.provider === current.provider && item.native_model === value);
    const levels = entry?.supported_reasoning_levels ?? REASONING_FALLBACK;
    const reasoning = levels.includes(current.reasoning_level) ? current.reasoning_level : levels[0];
    setCustomInvalidStages((prev) => ({ ...prev, [stageId]: false }));
    onStageModelChange(stageId, {
      ...current,
      native_model: value,
      reasoning_level: reasoning,
      is_custom: false,
    });
  };

  return (
    <section className="studio-launch-bar" aria-label="任务配置">
      {studio.workspace && studio.workspace.warnings.length > 0 && (
        <div className="warning-banner">{studio.workspace.warnings.join(" · ")}</div>
      )}

      {studio.errorBanner && (
        <div className="error-banner" role="alert">
          <strong className="mono">{studio.errorBanner.code}</strong>: {studio.errorBanner.message}
        </div>
      )}

      {!phaseBRunnable && phaseBReason && studio.activeWorkflow.nodes.length > 0 && (
        <div className="warning-banner" role="status">
          {phaseBReason}
        </div>
      )}

      <header className="launch-heading">
        <div className="studio-emblem" aria-hidden="true">
          <span className="orbit orbit-a" /><span className="orbit orbit-b" />
          <span className="nice-mark" />
        </div>
        <h1>今天想实现什么？</h1>
      </header>
      <div className="goal-composer">
        <label htmlFor={`${baseId}-goal`} className="visually-hidden">
          任务目标
        </label>
        <textarea
          id={`${baseId}-goal`}
          className="goal-textarea"
          rows={2}
          placeholder="描述你的任务，让多个 AI 协作完成…"
          value={studio.goal}
          onChange={(e) => onGoalChange(e.target.value)}
          onKeyDown={(e) => {
            if (!e.nativeEvent.isComposing && (e.ctrlKey || e.metaKey) && e.key === "Enter" && canLaunch) {
              e.preventDefault();
              void onLaunchMission();
            }
          }}
        />
        <div className="goal-composer-bar">
          <div className="goal-composer-actions">
            <button type="button" className="composer-tool" onClick={onOpenWorkflowEditor}>
              <NiceIcon icon={Nodes} />
              {autoRoute ? "自动编排" : "编辑工作流"}
            </button>
            <button type="button" className="composer-tool" onClick={() => revealOptions(".gate-toolbar input")}>
              <NiceIcon icon={ShieldCheck} />
              {gateLabel}{studio.gateMode === "strict_offline" ? " · 严格断网" : ""}
              <NiceIcon icon={ChevronDown} />
            </button>
          </div>
          {studio.workspace ? (
            <button type="button" className="btn-primary-pill" disabled={!canLaunch && studio.busyAction !== "wait_for_models"}
              title="Ctrl / ⌘ + Enter" onClick={() => void onLaunchMission()}>
              <NiceIcon icon={Play} />
              {studio.busyAction === "wait_for_models" ? "取消等待" : studio.workspace.discovery_pending
                ? "扫描后启动" : studio.busyAction === "launch_mission" ? "正在启动…" : "启动协作任务"}
            </button>
          ) : (
            <button type="button" className="btn-primary-pill" disabled={isBusy}
              onClick={() => void onBindWorkspace("open")}>
              <NiceIcon icon={FolderOpen} />选择仓库
            </button>
          )}
        </div>
      </div>
      <div className="draft-flow">
        <div className="draft-flow-head">
          <h2>{autoRoute ? "默认协作流程" : "协作流程"}</h2>
          <button type="button" className="btn-inline-link" onClick={onOpenWorkflowEditor}>
            编辑画布<NiceIcon icon={ArrowRight} />
          </button>
        </div>
        {isStandardGraph ? (
          <div className="draft-stages">
            {STAGE_META.map(({ id, label }) => {
              const node = studio.activeWorkflow.nodes.find(n => n.node_id === `node_${id}`)!;
              return (
                <button key={id} className="draft-stage" type="button" data-kind={node.kind}
                  title={`配置 ${node.title} · ${node.model.native_model}`}
                  onClick={() => revealOptions(`select[id$="-${id}-model"]`)}>
                  <NiceIcon icon={NODE_KIND_ICON[node.kind]} />
                  <span><strong>{node.title || label}</strong><small>{node.model.native_model || "选择模型"}</small></span>
                </button>
              );
            })}
          </div>
        ) : (
          <button type="button" className="custom-flow" onClick={onOpenWorkflowEditor}>
            <NiceIcon icon={Nodes} />
            {studio.activeWorkflow.nodes.length ? `${studio.activeWorkflow.nodes.length} 个节点 · ${studio.activeWorkflow.edges.length} 条连线` : "添加工作流节点"}
          </button>
        )}
      </div>

      {studio.routePreview && (
        <div className="route-preview-banner" role="status">
          <div className="route-preview-head">
            <span>
              <strong>当前路线</strong>：{ROUTE_NAMES[studio.routePreview.template_id] ?? studio.routePreview.template_id}
              {" · "}
              {RISK_LEVEL_LABEL[studio.routePreview.risk_level] ?? studio.routePreview.risk_level}
              {" · "}
              {studio.routePreview.estimated_node_count} 个节点 · 预计 {studio.routePreview.estimated_calls} 次模型调用
            </span>
            <div className="goal-composer-actions">
              {studio.routePreview.recommend_on_demand_generation && onGenerateWorkflowDag && (
                <button
                  type="button"
                  className="btn-inline-link"
                  disabled={isBusy || studio.workspace?.discovery_pending}
                  onClick={() => void onGenerateWorkflowDag()}
                >
                  <span>{studio.busyAction === "generate_dag" ? "生成中…" : "按需生成 DAG"}</span>
                </button>
              )}
              <button type="button" className="btn-inline-link" onClick={onOpenWorkflowEditor}>
                <NiceIcon icon={Sliders} />
                <span>预览 / 微调拓扑</span>
              </button>
            </div>
          </div>
          <RouteComparison route={studio.routePreview} pause={studio.pauseAfterPlanApproved} />
          {studio.routePreview.reasons.length > 0 && (
            <p className="route-preview-reasons text-muted">
              路由依据：{studio.routePreview.reasons.map(routeReason).join(" · ")}
            </p>
          )}
          {studio.routePreview.warnings.map((w, idx) => (
            <div className="warning-banner" key={`route-warn-${w.code}-${idx}`}>
              <strong className="mono">{w.code}</strong>：{w.message}
            </div>
          ))}
        </div>
      )}

      {replacements.length > 0 && <div className="provider-warning" role="status">
        以下模型未探测到，已有预设未更改。
        <ul>{replacements.map(({ node, suggested }) => <li key={node.node_id}>
          {node.title}：{providerLabel(node.model.provider)} / {node.model.native_model}
          {suggested && <> → {providerLabel(suggested.provider)} / {suggested.native_model}</>}
        </li>)}</ul>
        {replacements.some(r => r.suggested) && <button type="button" className="btn-inline-link"
          onClick={onApplySuggestedModels}>替换当前草稿中的缺失模型</button>}
      </div>}
      {/* Progressive-Disclosure Advanced Options: Models, Workflow, and Manual Quality Gates */}
      <details className="gate-disclosure" ref={options} onToggle={e => { if (e.currentTarget.open) onCheckModels(); }}>
        <summary className="gate-summary">
          <NiceIcon icon={Sliders} />
          <span>高级选项</span>
          <NiceIcon icon={ChevronDown} />
          {(commandCount > 0 || studio.hasCustomWorkflowConfig || studio.pauseAfterPlanApproved) && (
            <span className="text-muted tabular-nums">
              ({[
                studio.pauseAfterPlanApproved ? "方案确认" : "",
                studio.hasCustomWorkflowConfig ? "已自定义流程" : "",
                commandCount ? gateLabel : "",
              ].filter(Boolean).join(" · ")})
            </span>
          )}
        </summary>

        <div className="advanced-options-panel">
          <div className="goal-composer-bar">
            <label htmlFor={`${baseId}-pause-plan`} className="checkbox-inline">
              <input
                id={`${baseId}-pause-plan`}
                type="checkbox"
                checked={studio.pauseAfterPlanApproved}
                onChange={(e) => onPauseAfterPlanChange(e.target.checked)}
              />
              <span>方案通过后暂停确认</span>
            </label>

            <div className="goal-composer-actions">
              {onPreviewWorkflowRoute && (
                <button
                  type="button"
                  className="btn-ghost"
                  disabled={isBusy || studio.workspace === null || studio.workspace.discovery_pending || studio.goal.trim().length === 0}
                  onClick={() => void onPreviewWorkflowRoute()}
                >
                  <NiceIcon icon={Sliders} />
                  <span>{studio.busyAction === "preview_route" ? "匹配中…" : "智能匹配模板"}</span>
                </button>
              )}
              <button type="button" className="btn-ghost" onClick={onOpenWorkflowEditor}>
                <NiceIcon icon={Sliders} />
                <span>编辑画布</span>
              </button>
            </div>
          </div>

      {/* Frameless 4-Stage Model Row (standard linear template) OR Custom DAG Summary Strip */}
      {isStandardGraph ? (
        <div className="stage-selectors-container">
          <div className="stage-selectors-grid">
          {STAGE_META.map(({ id, step, label }) => {
            const sel = studio.stageModels[id];
            const providerCatalog = modelChoices(catalog, sel);
            const matchedEntry = providerCatalog.find((entry) => entry.native_model === sel.native_model);
            const reasoningOptions = matchedEntry?.supported_reasoning_levels ?? REASONING_FALLBACK;
            const isCustom = Boolean(sel.is_custom) || (sel.native_model !== "" && !matchedEntry);
            const customErrorId = `${baseId}-${id}-err`;
            const isCustomInvalid = Boolean(customInvalidStages[id]);

            return (
              <div className="stage-column" key={id}>
                <div className="stage-column-head">
                  <span className="stage-step-num tabular-nums">{step}</span>
                  <span className="stage-step-label">{label}</span>
                  {id === "implement" && fourStageDeferredGates && (
                    <span className="stage-tag-quiet">暂缓门禁</span>
                  )}
                </div>

                <div className="stage-fields">
                  <div className="field-pair">
                    <label htmlFor={`${baseId}-${id}-provider`} className="visually-hidden">
                      {label} Provider
                    </label>
                    <select
                      id={`${baseId}-${id}-provider`}
                      className="nice-select"
                      value={sel.provider}
                      disabled={studio.workspace?.discovery_pending || studio.modelPreview?.discovery_pending}
                      onFocus={onCheckModels}
                      onChange={(e) => handleProviderChange(id, e.target.value as ModelProvider)}
                    >
                      {ACTIVE_PROVIDERS.map(p => <option key={p} value={p}>{providerChoiceLabel(catalog, p)}</option>)}
                    </select>

                    <label htmlFor={`${baseId}-${id}-reasoning`} className="visually-hidden">
                      {label} 推理强度
                    </label>
                    <select
                      id={`${baseId}-${id}-reasoning`}
                      className="nice-select"
                      value={sel.reasoning_level}
                      onChange={(e) => onStageModelChange(id, { ...sel, reasoning_level: e.target.value })}
                    >
                      {reasoningOptions.map((lvl) => (
                        <option key={lvl} value={lvl}>
                          {lvl}
                        </option>
                      ))}
                    </select>
                  </div>

                  <label htmlFor={`${baseId}-${id}-model`} className="visually-hidden">
                    {label} 模型
                  </label>
                  <select
                    id={`${baseId}-${id}-model`}
                    className="nice-select"
                    value={isCustom ? "__custom__" : sel.native_model}
                    onChange={(e) => handleModelSelectChange(id, sel, e.target.value)}
                  >
                    {providerCatalog.map((entry) => (
                      <option key={entry.native_model} value={entry.native_model} disabled={!entry.available}>
                        {entry.label}
                      </option>
                    ))}
                    <option value="__custom__">自定义模型…</option>
                  </select>

                  {isCustom && (
                    <div className="custom-model-field">
                      <label htmlFor={`${baseId}-${id}-custom`} className="visually-hidden">
                        自定义模型 ID
                      </label>
                      <input
                        id={`${baseId}-${id}-custom`}
                        type="text"
                        required
                        pattern="^[A-Za-z0-9._:/-]{1,80}$"
                        spellCheck={false}
                        autoCorrect="off"
                        autoCapitalize="off"
                        placeholder="模型 ID"
                        className="nice-input mono"
                        value={sel.native_model}
                        aria-invalid={isCustomInvalid ? "true" : "false"}
                        aria-describedby={isCustomInvalid ? customErrorId : undefined}
                        onChange={(e) => {
                          const val = e.target.value;
                          onStageModelChange(id, { ...sel, native_model: val, is_custom: true });
                          if (isCustomInvalid && MODEL_ID_RE.test(val)) {
                            setCustomInvalidStages((prev) => ({ ...prev, [id]: false }));
                          }
                        }}
                        onBlur={(e) => {
                          const invalid = e.currentTarget.matches(":user-invalid") || !MODEL_ID_RE.test(sel.native_model);
                          setCustomInvalidStages((prev) => ({ ...prev, [id]: invalid }));
                        }}
                      />
                      <span id={customErrorId} className="field-error-text" hidden={!isCustomInvalid}>
                        仅允许 1-80 位字母、数字或 . _ : / -
                      </span>
                    </div>
                  )}
                </div>
              </div>
            );
          })}
          </div>
          {fourStageDeferredGates && (
            <p className="wf-field-hint">
              当前四阶段流程已开启「暂缓门禁」：实现提交候选时暂不跑全局门禁，需在运行视图的「候选与合并」标签页补跑门禁后才可完成正式审阅与双 SHA 合并。
            </p>
          )}
          {workflowAdvisories.length > 0 && (
            <div className="wf-preview-advisories">
              {workflowAdvisories.map((adv, idx) => (
                <div className="warning-banner" role="status" key={`${adv.code}-${idx}`}>
                  <strong>{adv.title}</strong>：{adv.message}
                </div>
              ))}
            </div>
          )}
        </div>
      ) : (
        <div className="workflow-preview-strip">
          <div className="workflow-preview-head">
            <span className="sidebar-heading">
              自定义工作流（{studio.activeWorkflow.nodes.length} 节点 · {studio.activeWorkflow.edges.length} 连线）
            </span>
            <button type="button" className="btn-inline-link" onClick={onOpenWorkflowEditor}>
              <NiceIcon icon={Sliders} />
              <span>编辑画布</span>
            </button>
          </div>
          {studio.activeWorkflow.nodes.length === 0 ? (
            <p className="text-muted">当前为空白画布，请先编辑工作流并添加至少一个节点</p>
          ) : (
            <div className="workflow-preview-nodes">
              {studio.activeWorkflow.nodes.map((node) => {
                const KindIcon = NODE_KIND_ICON[node.kind];
                return (
                  <div className="workflow-preview-node" key={node.node_id}>
                    <NiceIcon icon={KindIcon} className="icon-muted" />
                    <span className="workflow-preview-title">{node.title}</span>
                    <span className="mono text-muted">{node.model.native_model}</span>
                    {node.kind === "execute" && node.execution_mode === "modify_code" && node.gate_policy === "defer" && (
                      <span className="wf-node-badge-defer">暂缓门禁</span>
                    )}
                  </div>
                );
              })}
            </div>
          )}
          {workflowAdvisories.length > 0 && (
            <div className="wf-preview-advisories">
              {workflowAdvisories.map((adv, idx) => (
                <div className="warning-banner" role="status" key={`${adv.code}-${idx}`}>
                  <strong>{adv.title}</strong>：{adv.message}
                </div>
              ))}
            </div>
          )}
        </div>
      )}
        </div>

        <div className="gate-body">
          <GateCommandEditor
            baseId={baseId}
            commands={studio.gateCommands}
            onChange={onGateCommandsChange}
            disabled={isBusy}
            toolbar={
              <>
                <strong>{gateLabel}</strong>
                {studio.gateCommands.length > 0 && (
                  <button type="button" className="btn-inline-link" disabled={isBusy}
                    onClick={() => onGateCommandsChange([])}>
                    恢复自动测试
                  </button>
                )}
                <label className="checkbox-inline" title="本地模式使用候选工作树，测试仍以当前用户权限运行，可以联网。">
                  <input type="checkbox" checked={studio.gateMode === "strict_offline"} disabled={isBusy}
                    onChange={(e) => onStrictGatesChange(e.target.checked)} />
                  <span>严格断网门禁</span>
                </label>
              </>
            }
          >
            <p className="wf-field-hint">
              {commandCount
                ? "本次只运行你指定的测试命令。恢复自动测试会清空下方命令。"
                : "无需填写命令。代码写好后，Nice 会自动查找并运行测试。找不到测试时，会让执行模型补写一次。"}
            </p>

            {studio.gateMode === "strict_offline" && studio.workspace?.gate_environment?.strict_offline_ready === false && (
              <p role="status" className="text-warn">
                {studio.workspace.gate_environment.strict_offline_network_policy === "unverified_firewall_disabled"
                  ? "严格门禁未就绪：当前网络的防火墙未启用。"
                  : studio.workspace.gate_environment.strict_offline_reason || "严格断网门禁环境未就绪。"}
              </p>
            )}
          </GateCommandEditor>
        </div>
      </details>
    </section>
  );
}
