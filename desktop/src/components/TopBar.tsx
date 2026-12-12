import { useEffect, useState } from "react";
import { NiceIcon } from "./ui/NiceIcon";
import { ACTIVE_PROVIDERS, providerLabel, type ThemePreference } from "../shared/types";
import { Folder, FolderAdd, MoreH, Sun, Moon, Monitor } from "reicon-react";
import type { MissionStudioState } from "../state/missionState";
import { PopupMenu, type PopupMenuItem } from "./ui/PopupMenu";

const themes = [
  { id: "light", title: "浅色", icon: Sun },
  { id: "system", title: "跟随系统", icon: Monitor },
  { id: "dark", title: "深色", icon: Moon },
] as const;

function ThemeSwitcher() {
  const [theme, setTheme] = useState<ThemePreference | null>(null);
  const [notice, setNotice] = useState("");
  useEffect(() => {
    let active = true;
    window.niceDesktop.getAppMeta().then(meta => {
      if (active) setTheme(meta.theme);
    }).catch(() => { if (active) setTheme("system"); });
    return () => { active = false; };
  }, []);

  async function choose(next: ThemePreference) {
    setNotice("");
    try {
      const saved = await window.niceDesktop.setTheme(next);
      setTheme(next);
      if (!saved) setNotice("无法保存外观偏好，本次运行仍会使用所选主题。");
    } catch {
      setNotice("切换外观失败，请重试。");
    }
  }

  return (
    <div className="theme-switch" role="radiogroup" aria-label="外观">
      {themes.map(({ id, title, icon }) => (
        <label key={id} title={title}>
          <input type="radio" name="theme" value={id} aria-label={title}
            checked={theme === id} disabled={!theme} onChange={() => void choose(id)} />
          <NiceIcon icon={icon} />
        </label>
      ))}
      {notice && <button type="button" className="theme-notice" onClick={() => setNotice("")}>
        <span role="status">{notice}</span> ×
      </button>}
    </div>
  );
}

interface TopBarProps {
  studio: MissionStudioState;
  onRefreshModels: () => void;
  onCheckModels: () => void;
  onBindWorkspace: (mode?: "open" | "create") => void;
}

export function TopBar({ studio, onBindWorkspace, onRefreshModels, onCheckModels }: TopBarProps) {
  const statusTone = studio.workerConnected ? "ok" : "err";
  const statusText = studio.workerConnected ? "系统就绪" : "离线";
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
        <span className="nice-mark" aria-hidden="true" />
        <span className="brand-title">Nice <span>Studio</span></span>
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

        {studio.workspace && <details className="provider-status" onToggle={e => { if (e.currentTarget.open) onCheckModels(); }}>
          <summary>CLI 状态</summary>
          <div className="provider-status-panel" aria-label="CLI 探测结果">
            {ACTIVE_PROVIDERS.map(id => {
              const s = studio.workspace?.providers_status?.find(item => item.provider === id);
              const count = studio.workspace?.models_catalog.filter(m => m.provider === id && m.available).length ?? 0;
              const yesNo = (value: boolean | null | undefined) => value == null ? "未知" : value ? "是" : "否";
              const auth = s?.authenticated ?? (s?.status === "auth_required" ? false : null);
              return <div className="provider-status-row" key={id}>
                <strong>{providerLabel(id)}</strong> {s?.cli_version ?? ""}
                <small>安装：{yesNo(s?.installed)} · 登录：{yesNo(auth)} · 可用模型：{studio.workspace?.discovery_pending ? "扫描中" : count}</small>
                {s?.error && <small>{s.error}</small>}
                {id === "claude_code" && s?.models_available && <small>测试版 · 已读取 CLI 模型列表，未验证实际调用。</small>}
                {id === "opencode" && s?.status === "auth_required" && <small>可在 OpenCode 中运行 /connect 配置已有账号。</small>}
              </div>;
            })}
            <button type="button" className="btn-secondary" disabled={studio.busyAction !== null || studio.workspace.discovery_pending}
              onClick={onRefreshModels}>{studio.workspace.discovery_pending ? "扫描中…" : "重新扫描 CLI"}</button>
          </div>
        </details>}
        <ThemeSwitcher />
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
