import { ACTIVE_PROVIDERS, providerLabel } from "../shared/types";
import { Folder, FolderAdd, MoreH } from "reicon-react";
import type { MissionStudioState } from "../state/missionState";
import { PopupMenu, type PopupMenuItem } from "./ui/PopupMenu";

interface TopBarProps {
  studio: MissionStudioState;
  onRefreshModels: () => void;
  onBindWorkspace: (mode?: "open" | "create") => void;
}

export function TopBar({ studio, onBindWorkspace, onRefreshModels }: TopBarProps) {
  const statusTone = studio.workerConnected ? "ok" : "err";
  const statusText = studio.workerConnected ? "就绪" : "离线";
  const contextLabel = studio.workspace?.repo_label ?? null;

  const menuItems: PopupMenuItem[] = [
    {
      id: "create-project",
      label: "新建项目",
      icon: FolderAdd,
      disabled: studio.busyAction !== null,
      onSelect: () => onBindWorkspace("create"),
    },
    {
      id: "bind-repo",
      label: "绑定 Git 仓库",
      icon: Folder,
      disabled: studio.busyAction !== null,
      onSelect: () => onBindWorkspace("open"),
    },
  ];

  return (
    <header className="titlebar">
      <div className="titlebar-brand">
        <img
          className="brand-logo"
          src="/icon.png"
          alt=""
          width={26}
          height={26}
          decoding="async"
        />
        <span className="brand-title">Nice</span>
        {contextLabel && (
          <span className="brand-context mono" title={contextLabel}>
            {contextLabel}
          </span>
        )}
      </div>

      <div className="titlebar-actions">
        <span className="status-inline tabular-nums">
          <span className={`status-dot is-${statusTone}`} aria-hidden="true" />
          <span>{statusText}</span>
        </span>

        {studio.workspace && <details className="provider-status">
          <summary>CLI 状态</summary>
          <div className="provider-status-panel" aria-label="CLI 探测结果">
            {ACTIVE_PROVIDERS.map(id => {
              const s = studio.workspace?.providers_status?.find(item => item.provider === id);
              const yesNo = (value: boolean | null | undefined) => value == null ? "未知" : value ? "是" : "否";
              const auth = s?.authenticated ?? (s?.status === "auth_required" ? false : null);
              return <div className="provider-status-row" key={id}>
                <strong>{providerLabel(id)}</strong> {s?.cli_version ?? ""}
                <small>安装：{yesNo(s?.installed)} · 登录：{yesNo(auth)} · 模型可用：{yesNo(s?.models_available)}</small>
                {s?.error && <small>{s.error}</small>}
                {id === "opencode" && s?.status === "auth_required" && <small>可在 OpenCode 中运行 /connect 配置已有账号。</small>}
              </div>;
            })}
            <button type="button" className="btn-secondary" disabled={studio.busyAction !== null}
              onClick={onRefreshModels}>{studio.busyAction === "discover_models" ? "扫描中…" : "重新扫描 CLI"}</button>
          </div>
        </details>}
        <PopupMenu
          triggerLabel=""
          triggerAriaLabel="更多操作"
          triggerIcon={MoreH}
          triggerClassName="btn-icon-only"
          items={menuItems}
          align="end"
        />
      </div>
    </header>
  );
}
