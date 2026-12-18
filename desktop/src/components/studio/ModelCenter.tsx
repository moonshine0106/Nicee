import { useEffect, useRef, useState } from "react";
import { Check, Copy, Nodes, Refresh, Search, TerminalSquare, X } from "reicon-react";
import type { MissionStudioState, ModelOption } from "../../state/missionState";
import { ACTIVE_PROVIDERS, providerLabel, type ModelProvider, type StageId, type StageModelSelection } from "../../shared/types";
import { changeProvider, filterModels, pickModel, providerRows, stageIssue } from "../../shared/modelCenter";
import { modelChoices, providerChoiceLabel } from "../../shared/providerModels";
import { ModalDialog } from "../ui/ModalDialog";
import { NiceIcon } from "../ui/NiceIcon";
import { PopupMenu } from "../ui/PopupMenu";
import { NODE_KIND_ICON } from "./WorkflowCanvas";
import { STAGE_META } from "./stageMeta";
import "./modelCenter.css";

interface ModelCenterProps {
  studio: MissionStudioState;
  catalog: ModelOption[];
  initialPage: "providers" | StageId;
  onCheckModels: () => void;
  onRefresh: () => void;
  onChangeStage?: (id: StageId, model: StageModelSelection) => void;
  onClose: () => void;
}

type Row = ReturnType<typeof providerRows>[number];
type StageModels = MissionStudioState["stageModels"];
type Edits = Partial<StageModels>;

export function ModelCenter({ studio, catalog, initialPage, onCheckModels, onRefresh, onChangeStage, onClose }: ModelCenterProps) {
  const source = studio.workspace ?? studio.modelPreview;
  const pending = !!source?.discovery_pending;
  const rows = providerRows(source?.models_catalog ?? [], source?.providers_status);
  const [page, setPage] = useState<"stages" | ModelProvider | null>(initialPage === "providers" ? null : "stages");
  const [edits, setEdits] = useState<Edits>({});
  const first = useRef<HTMLSelectElement>(null);
  const [focus, setFocus] = useState<StageId | null>(initialPage === "providers" ? null : initialPage);
  const viewingStages = !!onChangeStage && page === "stages";
  const selected = rows.find(row => row.provider === page)
    ?? rows.find(row => row.models.length && row.provider === studio.stageModels.plan.provider)
    ?? rows.find(row => row.models.length) ?? rows[0];
  const changed = STAGE_META.filter(({ id }) => edits[id]);
  const invalid = changed.some(({ id }) => stageIssue(edits[id]!, catalog));
  const busy = pending || !!studio.busyAction;
  const failure = studio.modelScanError ?? (studio.errorBanner?.code === "DISCOVERY_FAILED" ? studio.errorBanner.message : "");
  const values = { ...studio.stageModels, ...edits };

  useEffect(() => { onCheckModels(); }, [onCheckModels]);
  useEffect(() => {
    if (viewingStages && focus && !busy) {
      first.current?.focus();
      setFocus(null);
    }
  }, [viewingStages, focus, busy]);

  function update(id: StageId, next: StageModelSelection) {
    const original = studio.stageModels[id];
    const same = original.provider === next.provider && original.native_model === next.native_model &&
      original.reasoning_level === next.reasoning_level && !!original.is_custom === !!next.is_custom;
    setEdits(prev => {
      const copy = { ...prev };
      if (same) delete copy[id];
      else copy[id] = next;
      return copy;
    });
  }

  return <ModalDialog open labelledBy="model-center-title" className="model-center" onResolve={onClose}>
    <header className="mc-header">
      <h2 id="model-center-title">模型与供应商</h2>
      <span className="mc-scope" title={studio.workspace?.repo_label}>{studio.workspace?.repo_label ?? "本机 CLI"}</span>
      <button type="button" className="btn-ghost mc-rescan" onClick={onRefresh} disabled={busy}>
        <NiceIcon icon={Refresh} />{pending ? "扫描中…" : "重新扫描"}
      </button>
      <form method="dialog"><button type="submit" className="btn-icon-only" aria-label="关闭模型与供应商">
        <NiceIcon icon={X} />
      </button></form>
    </header>
    <div className="mc-body">
      <nav className="mc-nav" aria-label="模型管理">
        {onChangeStage && <button type="button" className="mc-stages-link" aria-current={viewingStages ? "page" : undefined}
          onClick={() => setPage("stages")}>
          <NiceIcon icon={Nodes} />流程模型
          {changed.length > 0 && <span className="mc-count">{changed.length}</span>}
        </button>}
        <h3>供应商</h3>
        {rows.map(row => <button type="button" key={row.provider} data-provider={row.provider}
          aria-current={!viewingStages && row === selected ? "page" : undefined} onClick={() => setPage(row.provider)}>
          <span className="mc-provider-name">{providerLabel(row.provider)}</span>
          <span className="mc-state"><span className={`status-dot is-${pending ? "idle" : row.tone}`} />
            {pending ? "扫描中" : row.label}</span>
          {row.models.length > 0 && <span className="mc-count">{row.models.length}</span>}
        </button>)}
      </nav>
      <div className="mc-main">
        {failure && !pending && <p className="mc-warning" role="alert">
          {failure}{studio.modelScanError && rows.some(r => r.models.length) && " 下方保留上次的扫描结果。"}
        </p>}
        {viewingStages ? <div className="mc-settings">
          <div className="mc-heading"><h3>流程模型</h3><span>当前草稿</span></div>
          <div className="mc-grid mc-columns" aria-hidden="true">
            <span>阶段</span><span>供应商</span><span>模型</span><span>推理档位</span>
          </div>
          {STAGE_META.map(({ id, label }, index) => {
            const node = studio.activeWorkflow.nodes[index];
            const sel = values[id];
            const choices = modelChoices(catalog, sel);
            const match = choices.find(entry => entry.native_model === sel.native_model);
            const custom = !!sel.is_custom;
            const levels = match?.supported_reasoning_levels.length ? match.supported_reasoning_levels : ["low", "medium", "high", "xhigh"];
            const issue = edits[id] ? stageIssue(sel, catalog) : "";
            const title = node.title || label;
            return <div className="mc-grid mc-stage" key={id} data-stage={id} data-changed={!!edits[id]}>
              <div className="mc-stage-name" title={title}>
                <NiceIcon icon={NODE_KIND_ICON[node.kind]} />
                <strong>{title}</strong>
              </div>
              <select aria-label={label + "供应商"} className="nice-select" value={sel.provider} disabled={busy}
                title={providerChoiceLabel(catalog, sel.provider)}
                onChange={e => update(id, changeProvider(catalog, e.target.value as ModelProvider, sel))}>
                {ACTIVE_PROVIDERS.map(p => <option key={p} value={p}>{providerLabel(p)}</option>)}
              </select>
              <select id={`mc-${id}-model`} aria-label={label + "模型"} className="nice-select" ref={focus === id ? first : null}
                value={custom ? "__custom__" : sel.native_model} title={sel.native_model} disabled={busy}
                onChange={e => {
                  const entry = choices.find(m => m.native_model === e.target.value);
                  update(id, entry ? pickModel(entry, sel) : { ...sel, native_model: match?.available ? "" : sel.native_model, is_custom: true });
                }}>
                {!match && !custom && <option value={sel.native_model} disabled>{sel.native_model || "未配置"}</option>}
                {choices.map(entry => <option key={entry.native_model} value={entry.native_model} disabled={!entry.available}>
                  {entry.label}
                </option>)}
                <option value="__custom__">自定义模型…</option>
              </select>
              <select aria-label={label + "推理档位"} className="nice-select" disabled={busy} value={sel.reasoning_level}
                onChange={e => update(id, { ...sel, reasoning_level: e.target.value })}>
                {!levels.includes(sel.reasoning_level) && <option value={sel.reasoning_level} disabled={!!match}>{sel.reasoning_level}</option>}
                {levels.map(level => <option key={level} value={level}>{level}</option>)}
              </select>
              {custom && <input type="text" className="nice-input mono mc-custom" spellCheck={false}
                placeholder="输入模型 ID" aria-label={label + "自定义模型 ID"} disabled={busy}
                value={sel.native_model} aria-invalid={!!issue} aria-describedby={issue ? `mc-${id}-error` : undefined}
                onChange={e => update(id, { ...sel, native_model: e.target.value })} />}
              {issue ? <small className="mc-error" role="alert" id={`mc-${id}-error`}>{issue}</small>
                : !pending && source && !match?.available && <small className="mc-missing">当前扫描未发现此模型</small>}
            </div>;
          })}
        </div> : <ProviderDetail key={selected.provider} row={selected} pending={pending}
          onAssign={onChangeStage && !busy ? (stage, entry) => {
            update(stage, pickModel(entry, values[stage]));
            setFocus(stage);
            setPage("stages");
          } : undefined} />}
        {onChangeStage && (viewingStages || changed.length > 0) && <footer className="mc-footer">
          <span role="status">{changed.length ? `已修改 ${changed.length} 个阶段` : "仅应用到当前草稿，已保存的预设保持不变"}</span>
          <form method="dialog"><button type="submit" className="btn-ghost">取消</button></form>
          <button type="button" className="btn-primary-pill" disabled={!changed.length || busy || invalid}
            onClick={event => {
              for (const { id } of changed) onChangeStage(id, edits[id]!);
              event.currentTarget.closest("dialog")?.close();
            }}>应用到草稿</button>
        </footer>}
      </div>
    </div>
  </ModalDialog>;
}

function ProviderDetail({ row, pending, onAssign }: {
  row: Row;
  pending: boolean;
  onAssign?: (id: StageId, model: Row["models"][number]) => void;
}) {
  const { provider, models, status } = row;
  const [query, setQuery] = useState("");
  const [copy, setCopy] = useState("");
  const entries = filterModels(models, query);
  const search = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (!copy) return;
    const timer = window.setTimeout(() => setCopy(""), 2000);
    return () => window.clearTimeout(timer);
  }, [copy]);
  const hint = provider === "opencode" && status?.status === "auth_required"
    ? "请在 OpenCode 中运行 /connect 连接账号，然后重新扫描。"
    : provider === "claude_code" && status?.models_available ? "测试版 · 已读取 CLI 模型列表，尚未验证实际调用。"
    : status?.status === "auth_required" ? "请先在对应的 CLI 中登录，然后重新扫描。"
    : status?.status === "not_installed" ? "安装对应的 CLI 后，请重新扫描。" : "";
  const emptyTitle = pending ? "正在扫描本机 CLI…" : status?.status === "not_installed" ? "尚未安装 CLI"
    : status?.status === "auth_required" ? "登录后查看模型" : "暂未发现可用模型";
  return <section className="mc-detail" aria-label={providerLabel(provider)} aria-busy={pending}>
    <div className="mc-heading">
      <h3>{providerLabel(provider)}</h3>
      {status?.cli_version && <span className="mono" title={status.cli_version}>{status.cli_version}</span>}
    </div>
    <div className="mc-facts">
      <span>{status?.installed == null ? "安装状态未知" : status.installed ? "已安装" : "未安装"}</span>
      <span>{row.authenticated == null ? "登录状态未知" : row.authenticated ? "已登录" : "未登录"}</span>
      <span>{pending ? "正在扫描…" : `${models.length} 个可用模型`}</span>
    </div>
    {!models.length ? <div className="mc-unavailable" role="status">
      <NiceIcon icon={TerminalSquare} />
      <strong>{emptyTitle}</strong>
      {!pending && hint && <p>{hint}</p>}
      {!pending && status?.error && <p>{status.error}</p>}
    </div> : <>
      {(status?.error || hint) && <div className="mc-hint">{hint && <p>{hint}</p>}{status?.error && <p>{status.error}</p>}</div>}
      <div className="mc-search">
        <NiceIcon icon={Search} />
        <input type="text" ref={search} aria-label="搜索模型" placeholder="搜索模型名称、ID 或推理档位"
          value={query} onChange={e => setQuery(e.target.value)} onKeyDown={e => {
            if (e.key === "Escape" && (query || e.nativeEvent.isComposing || e.keyCode === 229)) {
              e.preventDefault();
              if (!e.nativeEvent.isComposing && e.keyCode !== 229) setQuery("");
            }
          }} />
        {query && <button type="button" aria-label="清空搜索" onClick={() => { setQuery(""); search.current?.focus(); }}>
          <NiceIcon icon={X} /></button>}
      </div>
      <div className="mc-list-heading"><h4>可用模型</h4><span className="tabular-nums">{query ? entries.length + " / " : ""}{models.length}</span>
        <span role="status">{copy === "!" ? "复制失败，请选中 ID 手动复制" : copy ? "已复制模型 ID" : ""}</span>
      </div>
      <ul className="mc-catalog" key={query}>
        {entries.map(model => <li key={model.native_model}>
          <div className="mc-identity">
            <strong title={model.native_model}>{model.native_model}</strong>
            <small>{model.supported_reasoning_levels.join("  ·  ") || "未提供推理档位"}</small>
          </div>
          <button type="button" className="btn-icon-only" title="复制模型 ID" aria-label={`复制 ${model.native_model}`}
            onClick={async () => {
              try { await navigator.clipboard.writeText(model.native_model); setCopy(model.native_model); }
              catch { setCopy("!"); }
            }}><NiceIcon icon={copy === model.native_model ? Check : Copy} /></button>
          {onAssign && <PopupMenu triggerClassName="mc-assign" triggerLabel="分配" triggerAriaLabel={`分配 ${model.native_model}`}
            items={STAGE_META.map(({ id, label }) => ({ id, label, onSelect: () => onAssign(id, model) }))} />}
        </li>)}
      </ul>
      {!entries.length && <p className="mc-empty" role="status">没有匹配的模型</p>}
    </>}
  </section>;
}
