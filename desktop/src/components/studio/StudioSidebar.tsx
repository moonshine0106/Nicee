import { type ReactNode, useRef, useState } from "react";
import { Add, BranchUp, Folder, FolderAdd, Sliders, Trash } from "reicon-react";
import type { MissionStudioState } from "../../state/missionState";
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
}

function missionDotClass(status: string): string {
  const s = status.toLowerCase();
  if (s === "completed" || s === "passed" || s === "merged") return "status-dot is-ok";
  if (s === "running") return "status-dot is-accent";
  if (s === "failed" || s === "blocked" || s === "aborted") return "status-dot is-err";
  if (s === "paused" || s === "awaiting_approval" || s === "ready_for_merge") return "status-dot is-warn";
  return "status-dot is-idle";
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
}: StudioSidebarProps) {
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
      {/* Workspace Binding */}
      <section className="sidebar-section">
        <div className="sidebar-section-head">
          <h2 className="sidebar-heading">工作区</h2>
        </div>

        {studio.busyAction === "create_project" ? (
          <p className="text-muted" role="status">
            正在创建项目…
          </p>
        ) : studio.workspace ? (
          <div className="workspace-summary tabular-nums">
            <div className="repo-name">{studio.workspace.repo_label}</div>
            <div className="workspace-branch mono">
              <NiceIcon icon={BranchUp} className="icon-muted" />
              <span>
                {studio.workspace.target_branch}@{studio.workspace.head_sha.slice(0, 7)}
              </span>
            </div>
            <div className="workspace-flags">
              <span className={studio.workspace.working_tree_clean ? "text-ok" : "text-warn"}>
                {studio.workspace.working_tree_clean ? "干净" : "有未提交改动"}
              </span>
              {!studio.workspace.git_isolation_ok && <span className="text-err">隔离受限</span>}
            </div>
          </div>
        ) : (
          <p className="text-muted">未绑定仓库</p>
        )}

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
            <span>绑定仓库</span>
          </button>
        </div>
      </section>

      {/* Preset Selector */}
      <section className="sidebar-section studio-preset-group">
        <div className="sidebar-section-head">
          <label htmlFor={`${baseId}-preset`} className="sidebar-heading">
            预设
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
          value={studio.selectedPresetId}
          onChange={(e) => onSelectPreset(e.target.value)}
        >
          {studio.presets.map((p) => (
            <option key={p.preset_id} value={p.preset_id}>
              {p.name}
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
              预设名称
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

        {!showPresetSave && (
          <div className="preset-workflow-row">
            <button
              type="button"
              className="btn-secondary wf-open-btn"
              data-workflow-action="edit"
              disabled={isBusy}
              onClick={onOpenWorkflowEditor}
            >
              <NiceIcon icon={Sliders} />
              <span>编辑工作流</span>
            </button>
            <span className="text-muted tabular-nums">
              {studio.activeWorkflow.nodes.length === 0
                ? "空白"
                : `${studio.activeWorkflow.nodes.length} 节点`}
            </span>
          </div>
        )}

        {studio.selectedPresetId !== "default-three-model-loop" && !showPresetSave && (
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

      {/* Recent Missions */}
      <section className="sidebar-section sidebar-missions">
        <div className="sidebar-section-head">
          <h2 className="sidebar-heading">任务</h2>
          {studio.missions.length > 0 && (
            <span className="text-muted tabular-nums">{studio.missions.length}</span>
          )}
        </div>

        {studio.missions.length === 0 ? (
          <p className="text-muted">暂无历史任务</p>
        ) : (
          <div className="mission-list" role="listbox" aria-label="历史协作任务">
            {studio.missions.map((m) => {
              const selected = studio.selectedMissionHandle === m.mission_handle;
              return (
                <button
                  key={m.mission_handle}
                  type="button"
                  role="option"
                  aria-selected={selected}
                  disabled={isBusy}
                  className="mission-list-item"
                  onClick={() => void onSelectMission(m.mission_handle)}
                >
                  <span className={missionDotClass(m.status)} aria-hidden="true" />
                  <span className="mission-list-content">
                    <span className="mission-list-goal">{m.goal}</span>
                    <span className="mission-list-meta mono tabular-nums">
                      <span className="mission-list-id">{m.mission_id}</span>
                      <span>{m.status}</span>
                    </span>
                  </span>
                </button>
              );
            })}
          </div>
        )}
      </section>
    </aside>
  );
}
