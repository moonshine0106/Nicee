import { Folder, FolderAdd, MoreH } from "reicon-react";
import type { MissionStudioState } from "../state/missionState";
import { PopupMenu, type PopupMenuItem } from "./ui/PopupMenu";

interface TopBarProps {
  studio: MissionStudioState;
  onBindWorkspace: (mode?: "open" | "create") => void;
}

export function TopBar({ studio, onBindWorkspace }: TopBarProps) {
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
