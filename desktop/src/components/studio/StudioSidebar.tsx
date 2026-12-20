import { BUILTIN_PRESET_ID } from "../../shared/types";
import { type ReactNode, useEffect, useRef, useState } from "react";
import { Add, BranchUp, Folder, FolderAdd, Nodes, Trash, PenSquare, ChevronDown } from "reicon-react";
import type { MissionStudioState } from "../../state/missionState";
import { MissionHistory } from "./MissionHistory";
import { NiceIcon } from "../ui/NiceIcon";

interface StudioSidebarProps {
  baseId: string;
  studio: MissionStudioState;
  isBusy: boolean;
  onBindWorkspace: (mode?: "open" | "create") => Promise<void>;
  onSelectPreset: (presetId: string) => void;
  onSavePreset: (name: string) => Promise<boolean>;
  onDeletePreset: (presetId: string) => Promise<void>;
  onOpenWorkflowEditor: () => void;
  onSelectMission: (missionHandle: string) => Promise<void>;
  attentionInbox: ReactNode;
  attentionHandles: Set<string>;
  composing: boolean;
  onCompose: () => void;
}

export function StudioSidebar({
  baseId,
  studio,
  isBusy,
  onBindWorkspace,
  onSelectPreset,
  onSavePreset,
  onDeletePreset,
  onOpenWorkflowEditor,
  onSelectMission,
  attentionInbox,
  attentionHandles,
  composing,
  onCompose,
}: StudioSidebarProps) {
  const [showWorkspaceActions, setShowWorkspaceActions] = useState(false);
  useEffect(() => setShowWorkspaceActions(false), [studio.workspace?.workspace_handle]);
  const [showPresetSave, setShowPresetSave] = useState(false);
  const [presetNameDraft, setPresetNameDraft] = useState("");
  const newPresetButton = useRef<HTMLButtonElement>(null);

  const closePresetForm = () => {
    setShowPresetSave(false);
    setPresetNameDraft("");
    requestAnimationFrame(() => newPresetButton.current?.focus());
  };

  const saveNewPreset = async () => {
    const name = presetNameDraft.trim();
    if (!isBusy && name && (await onSavePreset(name))) {
      closePresetForm();
    }
  };

  return (
    <aside className="studio-sidebar" aria-label="工作区与任务列表">
      <section className="sidebar-section sidebar-workspace" aria-label="工作区">
        {studio.busyAction === "create_project" ? <p className="text-muted" role="status">正在创建项目…</p>
          : studio.workspace ? <>
            <button type="button" className="workspace-toggle" aria-expanded={showWorkspaceActions}
              title="新建项目或切换仓库" aria-label={studio.workspace.repo_label + "，新建项目或切换仓库"} onClick={() => setShowWorkspaceActions(value => !value)}>
              <NiceIcon icon={Folder} className="workspace-icon" />
              <span className="workspace-summary">
                <span className="repo-name" title={studio.workspace.repo_label}>{studio.workspace.repo_label}</span>
                <span className="workspace-branch mono" title={studio.workspace.target_branch + "@" + studio.workspace.head_sha}>
                  <NiceIcon icon={BranchUp} /><span>{studio.workspace.target_branch}</span>
                  <span>{studio.workspace.head_sha.slice(0, 7)}</span>
                </span>
              </span>
              <NiceIcon icon={ChevronDown} className="workspace-chevron" />
            </button>
            {(!studio.workspace.working_tree_clean || !studio.workspace.git_isolation_ok) && <div className="workspace-flags">
              {!studio.workspace.working_tree_clean && <span className="text-warn">有未提交改动</span>}
              {!studio.workspace.git_isolation_ok && <span className="text-err">隔离受限</span>}
            </div>}
          </> : <h2 className="sidebar-heading">工作区</h2>}
        {(!studio.workspace || showWorkspaceActions) && (
          <div className="sidebar-actions">
            <button
              type="button"
              className="btn-secondary"
              data-workspace-action="create"
              disabled={isBusy}
              onClick={() => void onBindWorkspace("create")}
            >
              <NiceIcon icon={FolderAdd} />
              <span>新建项目</span>
            </button>
            <button
              type="button"
              className="btn-ghost"
              disabled={isBusy}
              onClick={() => void onBindWorkspace("open")}
            >
              <NiceIcon icon={Folder} />
              <span>{studio.workspace ? "切换仓库" : "绑定仓库"}</span>
            </button>
          </div>
        )}
      </section>

      <nav className="studio-nav" aria-label="工坊导航">
        <button type="button" data-studio-action="compose" aria-current={composing ? "page" : undefined} disabled={isBusy} onClick={onCompose}>
          <NiceIcon icon={PenSquare} />新建任务
        </button>
        <button type="button" data-workflow-action="edit" disabled={isBusy} onClick={onOpenWorkflowEditor}>
          <NiceIcon icon={Nodes} />编辑工作流
          <span className="nav-count" title="工作流节点数">{studio.activeWorkflow.nodes.length} 节点</span>
        </button>
      </nav>
      {/* Preset Selector */}
      <section className="sidebar-section studio-preset-group">
        <div className="sidebar-section-head">
          <label htmlFor={`${baseId}-preset`} className="sidebar-heading">
            工作流预设
          </label>
          {!showPresetSave && (
            <button
              type="button"
              className="btn-inline-link"
              ref={newPresetButton}
              disabled={isBusy}
              onClick={() => setShowPresetSave(true)}
            >
              <NiceIcon icon={Add} />
              <span>新建预设</span>
            </button>
          )}
        </div>

        <select
          id={`${baseId}-preset`}
          className="nice-select"
          title={studio.presets.find(p => p.preset_id === studio.selectedPresetId)?.name}
          value={studio.selectedPresetId}
          onChange={(e) => onSelectPreset(e.target.value)}
        >
          {studio.presets.map((p) => (
            <option key={p.preset_id} value={p.preset_id}>
              {p.preset_id === BUILTIN_PRESET_ID ? "默认四阶段协作" : p.name}
            </option>
          ))}
        </select>

        {showPresetSave && (
          <form
            className="preset-inline-form"
            aria-label="新建模型预设"
            onSubmit={(event) => {
              event.preventDefault();
              void saveNewPreset();
            }}
            onKeyDown={(event) => {
              if (!isBusy && !event.nativeEvent.isComposing && event.key === "Escape") {
                event.preventDefault();
                closePresetForm();
              }
            }}
          >
            <label htmlFor={`${baseId}-preset-name`} className="visually-hidden">
              工作流预设名称
            </label>
            <input
              id={`${baseId}-preset-name`}
              type="text"
              className="nice-input"
              placeholder="预设名称"
              value={presetNameDraft}
              maxLength={80}
              autoFocus
              readOnly={isBusy}
              onChange={(e) => setPresetNameDraft(e.target.value)}
            />
            <div className="preset-form-actions">
              <button
                type="submit"
                className="btn-primary-compact"
                disabled={presetNameDraft.trim().length === 0 || isBusy}
              >
                {studio.busyAction === "save_preset" ? "保存中…" : "保存"}
              </button>
              <button type="button" className="btn-ghost" disabled={isBusy} onClick={closePresetForm}>
                取消
              </button>
            </div>
          </form>
        )}

        {studio.selectedPresetId !== BUILTIN_PRESET_ID && !showPresetSave && (
          <button
            type="button"
            className="btn-ghost is-danger intent-reveal"
            disabled={isBusy}
            onClick={() => void onDeletePreset(studio.selectedPresetId)}
          >
            <NiceIcon icon={Trash} />
            <span>删除当前预设</span>
          </button>
        )}
      </section>

      {attentionInbox}

      <MissionHistory key={studio.workspace ? studio.workspace.workspace_handle + ":" + studio.workspace.repo_common_dir_sha256 : "unbound"}
        repo={studio.workspace?.repo_common_dir_sha256 ?? ""} missions={studio.missions}
        selected={composing ? null : studio.selectedMissionHandle} attention={attentionHandles}
        disabled={isBusy} onSelect={onSelectMission} />
    </aside>
  );
}
