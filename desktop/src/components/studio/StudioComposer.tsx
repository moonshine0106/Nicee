import { useMemo, useRef, useState } from "react";
import { Add, ArrowRight, ChevronDown, FolderOpen, Nodes, Play, ShieldCheck, Sliders } from "reicon-react";
import { StudioWhale } from "./StudioWhale";
import { ProjectNotes } from "./ProjectNotes";
import { readWishFile } from "./wishFiles";
import type { WishFile, StageId } from "../../shared/types";
import { missingModel, suggestModel } from "../../shared/providerModels";
import { providerLabel } from "../../shared/types";
import { analyzeWorkflowAdvisories, isStandardFourStageGraph, reviewModes, reviewLimitText } from "../../shared/workflowGraph";
import { draftTestSettings, type MissionStudioState, type ModelOption } from "../../state/missionState";
import { NiceIcon } from "../ui/NiceIcon";
import { NODE_KIND_ICON } from "./WorkflowCanvas";
import { GateCommandEditor } from "./GateCommandEditor";
import { RouteComparison } from "./RouteComparison";
import { ROUTE_NAMES, routeReason } from "./routeLaneGuide";
import { STAGE_META } from "./stageMeta";

interface StudioComposerProps {
  baseId: string;
  studio: MissionStudioState;
  catalog: ModelOption[];
  isBusy: boolean;
  canLaunch: boolean;
  phaseBRunnable: boolean;
  phaseBReason: string | null;
  onApplySuggestedModels: () => void;
  onConfigureModels: (stageId: StageId) => void;
  onOpenWorkflowEditor: () => void;
  onCheckModels: () => void;
  onGoalChange: (goal: string) => void;
  onPauseAfterPlanChange: (checked: boolean) => void;
  onReviewModeChange: (mode: MissionStudioState["activeWorkflow"]["review_mode"]) => void;
  onGateKindChange: (kind: MissionStudioState["gateKind"]) => void;
  onStrictGatesChange: (strict: boolean) => void;
  onGateCommandsChange: (commands: string[][]) => void;
  onPreviewWorkflowRoute?: () => Promise<void>;
  onGenerateWorkflowDag?: () => Promise<void>;
  onFilesChange: (handle: string, files: WishFile[]) => void;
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
  onConfigureModels,
  onOpenWorkflowEditor,
  onCheckModels,
  onGoalChange,
  onPauseAfterPlanChange,
  onReviewModeChange,
  onGateKindChange,
  onStrictGatesChange,
  onGateCommandsChange,
  onPreviewWorkflowRoute,
  onGenerateWorkflowDag,
  onLaunchMission,
  onFilesChange,
  onBindWorkspace,
}: StudioComposerProps) {
  const isStandardGraph = isStandardFourStageGraph(studio.activeWorkflow);
  const options = useRef<HTMLDetailsElement>(null);
  const autoRoute = studio.workflowSource === "manual" && !studio.hasCustomWorkflowConfig;
  const fileInput = useRef<HTMLInputElement>(null);
  const [reading, setReading] = useState(false);
  const [fileError, setFileError] = useState("");
  const files = studio.attachments ?? [];
  const handle = studio.workspace?.workspace_handle;
  async function addFiles(incoming: FileList) {
    if (!handle || !incoming.length || reading || isBusy) return;
    setReading(true);
    setFileError("");
    try {
      if (files.length + incoming.length > 4) throw new Error("每次最多添加 4 个附件。");
      const next = [...files, ...await Promise.all(Array.from(incoming, readWishFile))];
      if (next.reduce((bytes, f) => bytes + f.data.length, 0) > 640000) throw new Error("附件合计超过 480 KB，请缩小图片或减少文件。");
      onFilesChange(handle, next);
    } catch (e) {
      setFileError(e instanceof Error && !(e instanceof TypeError || e instanceof DOMException) ? e.message
        : "附件无法读取，请使用可打开的图片或 UTF-8 文本。");
    } finally { setReading(false); }
  }
  const commandCount = draftTestSettings(studio.gateCommands).gate_commands.length;
  const gateLabel = studio.gateKind === "web" ? "网页验收" : studio.gateKind === "auto" ? "自动检测" : "自定义测试 · " + commandCount + " 条";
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
        <h1>今天想实现什么？</h1>
        <StudioWhale />
      </header>
      <div className="goal-composer" onDragOver={e => e.preventDefault()} onDrop={e => {
        e.preventDefault();
        void addFiles(e.dataTransfer.files);
      }} onPaste={e => {
        if (e.clipboardData.files.length) { e.preventDefault(); void addFiles(e.clipboardData.files); }
      }}>
        <label htmlFor={`${baseId}-goal`} className="visually-hidden">
          任务目标
        </label>
        <textarea
          id={`${baseId}-goal`}
          className="goal-textarea"
          rows={2}
          placeholder={handle ? "描述任务，或拖入截图和文本文件…" : "写下想法，选择仓库后开始协作…"}
          value={studio.goal}
          onChange={(e) => onGoalChange(e.target.value)}
          onKeyDown={(e) => {
            if (!e.nativeEvent.isComposing && (e.ctrlKey || e.metaKey) && e.key === "Enter" && !reading && canLaunch) {
              e.preventDefault();
              void onLaunchMission();
            }
          }}
        />
        {files.length > 0 && <div className="wish-files">
          {files.map((file, i) => <button type="button" key={i} className="btn-secondary"
            title={"移除 " + file.name} disabled={isBusy || reading}
            onClick={() => onFilesChange(handle!, files.filter((_, j) => i !== j))}>
            {file.mime.startsWith("image/") && <img src={"data:" + file.mime + ";base64," + file.data} alt="" />}
            {file.name} ×
          </button>)}
          <span className="text-muted">附件将交给读取节点，后续节点复用摘要。</span>
        </div>}
        {fileError && <p role="alert" className="text-err">{fileError}</p>}
        <div className="goal-composer-bar">
          <div className="goal-composer-actions">
            {handle && <>
              <input type="file" hidden multiple ref={fileInput} onChange={e => {
                if (e.target.files) void addFiles(e.target.files);
                e.target.value = "";
              }} />
              <button type="button" disabled={reading || isBusy} className="composer-tool"
                title="粘贴截图或拖入图片、UTF-8 文本" onClick={() => fileInput.current?.click()}>
                <NiceIcon icon={Add} />{reading ? "读取中…" : "附件"}
              </button>
            </>}
            <button type="button" className="composer-tool" onClick={onOpenWorkflowEditor}>
              <NiceIcon icon={Nodes} />
              {autoRoute ? "自动编排" : "编辑工作流"}
            </button>
            <button type="button" className="composer-tool" onClick={() => revealOptions(".gate-choice button[aria-pressed=true]")}>
              <NiceIcon icon={ShieldCheck} />
              {gateLabel}{studio.gateMode === "strict_offline" ? " · 严格断网" : ""}
              <NiceIcon icon={ChevronDown} />
            </button>
          </div>
          {studio.workspace ? (
            <button type="button" className="btn-primary-pill" disabled={reading || (!canLaunch && studio.busyAction !== "wait_for_models")}
              title="Ctrl / ⌘ + Enter" onClick={() => void onLaunchMission()}>
              <NiceIcon icon={Play} />
              {studio.busyAction === "wait_for_models" ? "取消等待" : studio.workspace.discovery_pending
                ? "扫描后启动" : studio.busyAction === "launch_mission" ? "正在启动…" :
                  studio.routePreview?.template_id === "competition" ? "确认启动双方案" : "启动协作任务"}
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
          <div className="draft-flow-actions">
            {isStandardGraph && <button type="button" className="btn-inline-link" aria-haspopup="dialog"
              onClick={() => onConfigureModels("plan")}>配置模型</button>}
            <button type="button" className="btn-inline-link" onClick={onOpenWorkflowEditor}>
              编辑画布<NiceIcon icon={ArrowRight} />
            </button>
          </div>
        </div>
        {!studio.routePreview && !autoRoute && studio.activeWorkflow.delivery_mode === "competition" && (
          <p className="text-muted">双方案竞选 · 预计 6 次模型调用，返工另计。两个版本分别测试、终审，由你选择一个合并。</p>
        )}
        {isStandardGraph ? (
          <div className="draft-stages">
            {STAGE_META.map(({ id, label }) => {
              const node = studio.activeWorkflow.nodes.find(n => n.node_id === `node_${id}`)!;
              return (
                <button key={id} className="draft-stage" type="button" data-kind={node.kind}
                  title={`配置 ${node.title} · ${node.model.native_model}`}
                  aria-haspopup="dialog" onClick={() => onConfigureModels(id)}>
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
      <div className="launch-options">
        {handle && <ProjectNotes key={handle} handle={handle} />}
        <details className="gate-disclosure" ref={options} onToggle={e => {
          if (!e.currentTarget.open) return;
          onCheckModels();
          if (!e.currentTarget.querySelector(".advanced-options-panel:focus-within")) {
            e.currentTarget.scrollIntoView({ block: "nearest" });
          }
        }}>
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
            {!autoRoute && studio.activeWorkflow.delivery_mode && <p className="text-muted">
              交付方式 · {({ auto_merge: "完整审阅后确认合并", confirm: "审阅后确认合并", candidate: "仅生成候选", competition: "双方案 · 手动选一个合并" })[studio.activeWorkflow.delivery_mode]}
            </p>}
            <div className="goal-composer-bar">
              <label htmlFor={baseId + "-review-mode"}>验收标准</label>
              <select className="nice-select" id={baseId + "-review-mode"} disabled={isBusy}
                value={studio.activeWorkflow.review_mode ?? "standard"}
                onChange={e => onReviewModeChange(e.target.value as keyof typeof reviewModes)}>
                {Object.entries(reviewModes).map(([key, value]) => <option key={key} value={key}>{value.title}</option>)}
              </select>
              <span className="text-muted">{reviewLimitText(studio.activeWorkflow,
                autoRoute ? "auto" : studio.workflowSource === "manual" ? "custom" : "preview")}</span>
            </div>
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

        {isStandardGraph ? (
          <>
            <button type="button" className="btn-inline-link model-settings-link"
              aria-haspopup="dialog" onClick={() => onConfigureModels("plan")}>
              配置各阶段模型<NiceIcon icon={ArrowRight} />
            </button>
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
          </>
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
            <div className="gate-choice" role="group" aria-label="验收方式">
              {(["web", "auto", "custom"] as const).map((kind) => (
                <button key={kind} type="button" disabled={isBusy} aria-pressed={studio.gateKind === kind}
                  onClick={() => onGateKindChange(kind)}>
                  {{web: "网页验收", auto: "自动检测", custom: "自定义测试"}[kind]}
                </button>
              ))}
              <label className="checkbox-inline" title="默认在候选工作树中以当前用户权限执行，允许联网。">
                <input type="checkbox" checked={studio.gateMode === "strict_offline"} disabled={isBusy}
                  onChange={(e) => onStrictGatesChange(e.target.checked)} />
                <span>严格断网</span>
              </label>
            </div>
            <p className="wf-field-hint">
              {{web: "适合静态网页。后台浏览器会打开页面并截图。可以在愿望末尾另起一行写网页操作步骤。",
                auto: "从项目中查找测试并运行。仅在信任项目代码时使用，本地模式允许联网。",
                custom: "逐项填写程序和参数。启动时会请你确认实际执行的命令。"}[studio.gateKind]}
            </p>
            {studio.gateKind === "custom" && (
              <GateCommandEditor baseId={baseId} commands={studio.gateCommands} onChange={onGateCommandsChange} disabled={isBusy} />
            )}
              {studio.gateMode === "strict_offline" && studio.workspace?.gate_environment?.strict_offline_ready === false && (
                <p role="status" className="text-warn">
                  {studio.workspace.gate_environment.strict_offline_network_policy === "unverified_firewall_disabled"
                    ? "严格门禁未就绪：当前网络的防火墙未启用。"
                    : studio.workspace.gate_environment.strict_offline_reason || "严格断网门禁环境未就绪。"}
                </p>
              )}
          </div>
        </details>
      </div>
    </section>
  );
}
