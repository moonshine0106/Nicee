import { type ComponentType, type KeyboardEvent, useEffect, useId, useRef } from "react";
import { ChevronRight } from "reicon-react";
import { NiceIcon, type ReiconComponentProps } from "./NiceIcon";

export interface PopupMenuItem {
  id: string;
  label: string;
  icon?: ComponentType<ReiconComponentProps>;
  disabled?: boolean;
  danger?: boolean;
  onSelect?: () => void;
  children?: PopupMenuItem[];
}

interface PopupMenuProps {
  triggerLabel: string;
  triggerAriaLabel?: string;
  triggerIcon?: ComponentType<ReiconComponentProps>;
  triggerClassName?: string;
  items: PopupMenuItem[];
  align?: "start" | "end";
}

const OPEN_DELAY_MS = 120;
const CLOSE_DELAY_MS = 280;

function supportsFocusgroup(): boolean {
  return typeof HTMLElement !== "undefined" && "focusGroup" in HTMLElement.prototype;
}

function supportsInvokerCommands(): boolean {
  return typeof HTMLButtonElement !== "undefined" && "commandForElement" in HTMLButtonElement.prototype;
}

function getDirectMenuItems(container: HTMLElement | null): HTMLButtonElement[] {
  if (!container) return [];
  return Array.from(container.querySelectorAll<HTMLButtonElement>(":scope > [data-menu-item='true']:not(:disabled)"));
}

/**
 * Desktop multi-level menu built on native Popover API + CSS Anchor Positioning,
 * with open/close hover delays and a dynamic CSS safe-triangle corridor (DESIGN.md §4 + modern-web-guidance/menu).
 */
export function PopupMenu({
  triggerLabel,
  triggerAriaLabel,
  triggerIcon,
  triggerClassName,
  items,
  align = "end",
}: PopupMenuProps) {
  const idBase = useId().replace(/:/g, "");
  const menuId = `nice-menu-${idBase}`;
  const anchorName = `--anchor-${idBase}`;
  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const rootPopoverRef = useRef<HTMLDivElement | null>(null);
  const rootListRef = useRef<HTMLDivElement | null>(null);
  const submenuRefs = useRef<Record<string, HTMLDivElement | null>>({});
  const openTimerRef = useRef<number | null>(null);
  const closeTimerRef = useRef<number | null>(null);
  const openSubmenuIdRef = useRef<string | null>(null);

  const clearTimers = () => {
    if (openTimerRef.current !== null) {
      window.clearTimeout(openTimerRef.current);
      openTimerRef.current = null;
    }
    if (closeTimerRef.current !== null) {
      window.clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
  };

  useEffect(() => clearTimers, []);

  const hideSubmenu = (subId: string | null) => {
    if (!subId) return;
    const el = submenuRefs.current[subId];
    if (el) {
      delete el.dataset.bridge;
      if (el.matches(":popover-open")) {
        try {
          el.hidePopover();
        } catch {
          // Ignore if already hidden.
        }
      }
    }
    if (openSubmenuIdRef.current === subId) {
      openSubmenuIdRef.current = null;
    }
  };

  const showSubmenu = (subId: string) => {
    if (openSubmenuIdRef.current && openSubmenuIdRef.current !== subId) {
      hideSubmenu(openSubmenuIdRef.current);
    }
    const el = submenuRefs.current[subId];
    if (!el) return;
    if (!el.matches(":popover-open")) {
      try {
        el.showPopover();
      } catch {
        // Ignore if trigger disconnected.
      }
    }
    openSubmenuIdRef.current = subId;
  };

  const closeAll = () => {
    clearTimers();
    hideSubmenu(openSubmenuIdRef.current);
    const root = rootPopoverRef.current;
    if (root && root.matches(":popover-open")) {
      try {
        root.hidePopover();
      } catch {
        // Ignore.
      }
    }
  };

  const canHover = () => typeof window !== "undefined" && window.matchMedia("(hover: hover)").matches;

  const scheduleOpenSubmenu = (subId: string) => {
    if (!canHover()) return;
    clearTimers();
    openTimerRef.current = window.setTimeout(() => {
      showSubmenu(subId);
    }, OPEN_DELAY_MS);
  };

  const scheduleCloseSubmenu = (subId: string, pointerX?: number, pointerY?: number) => {
    if (!canHover()) return;
    clearTimers();
    const sub = submenuRefs.current[subId];
    if (sub && sub.matches(":popover-open") && pointerX !== undefined && pointerY !== undefined) {
      const rect = sub.getBoundingClientRect();
      sub.style.setProperty("--pointer-x", `${Math.round(pointerX - rect.left)}px`);
      sub.style.setProperty("--pointer-y", `${Math.round(pointerY - rect.top)}px`);
      sub.dataset.bridge = "true";
    }
    closeTimerRef.current = window.setTimeout(() => {
      hideSubmenu(subId);
    }, CLOSE_DELAY_MS);
  };

  const handleMenuKeyDown = (e: KeyboardEvent<HTMLDivElement>, listEl: HTMLElement | null, isSubmenu: boolean) => {
    if (e.key === "Escape") {
      e.preventDefault();
      if (isSubmenu) {
        hideSubmenu(openSubmenuIdRef.current);
      } else {
        closeAll();
        triggerRef.current?.focus();
      }
      return;
    }
    if (isSubmenu && e.key === "ArrowLeft") {
      e.preventDefault();
      hideSubmenu(openSubmenuIdRef.current);
      return;
    }
    if (supportsFocusgroup()) {
      return;
    }
    const menuItems = getDirectMenuItems(listEl);
    if (menuItems.length === 0) return;
    const currentIndex = menuItems.indexOf(document.activeElement as HTMLButtonElement);
    let nextIndex = -1;
    if (e.key === "ArrowDown") {
      nextIndex = currentIndex < 0 ? 0 : (currentIndex + 1) % menuItems.length;
    } else if (e.key === "ArrowUp") {
      nextIndex = currentIndex <= 0 ? menuItems.length - 1 : currentIndex - 1;
    } else if (e.key === "Home") {
      nextIndex = 0;
    } else if (e.key === "End") {
      nextIndex = menuItems.length - 1;
    }
    if (nextIndex >= 0) {
      e.preventDefault();
      menuItems[nextIndex]?.focus();
    }
  };

  const useNativeInvoker = supportsInvokerCommands();

  return (
    <div className="popup-menu-root">
      <button
        ref={triggerRef}
        type="button"
        className={triggerClassName ?? "btn-ghost"}
        style={{ anchorName } as React.CSSProperties}
        aria-haspopup="menu"
        aria-label={triggerAriaLabel}
        {...(useNativeInvoker
          ? ({ commandfor: menuId, command: "toggle-popover" } as Record<string, string>)
          : {
              onClick: () => {
                const root = rootPopoverRef.current;
                if (!root) return;
                if (root.matches(":popover-open")) {
                  closeAll();
                } else {
                  root.showPopover();
                }
              },
            })}
      >
        {triggerIcon && <NiceIcon icon={triggerIcon} />}
        {triggerLabel && <span>{triggerLabel}</span>}
      </button>

      <div
        ref={rootPopoverRef}
        id={menuId}
        popover="auto"
        className={`nice-popover-menu align-${align}`}
        style={{ positionAnchor: anchorName } as React.CSSProperties}
        onToggle={(event) => {
          const nativeEvent = event.nativeEvent as ToggleEvent;
          if (nativeEvent.newState === "open") {
            requestAnimationFrame(() => {
              getDirectMenuItems(rootListRef.current)[0]?.focus();
            });
          } else {
            clearTimers();
            hideSubmenu(openSubmenuIdRef.current);
          }
        }}
      >
        <div
          ref={rootListRef}
          className="nice-menu-list"
          role="menu"
          {...({ focusgroup: "menu nomemory" } as Record<string, string>)}
          onKeyDown={(e) => handleMenuKeyDown(e, rootListRef.current, false)}
        >
          {items.map((item) => {
            const hasChildren = Boolean(item.children && item.children.length > 0);
            const subId = `${menuId}-sub-${item.id}`;
            const subAnchor = `--sub-anchor-${idBase}-${item.id}`;

            if (!hasChildren) {
              return (
                <button
                  key={item.id}
                  type="button"
                  role="menuitem"
                  data-menu-item="true"
                  disabled={item.disabled}
                  className={item.danger ? "nice-menu-item is-danger" : "nice-menu-item"}
                  onPointerEnter={() => {
                    if (openSubmenuIdRef.current) {
                      clearTimers();
                      closeTimerRef.current = window.setTimeout(() => {
                        hideSubmenu(openSubmenuIdRef.current);
                      }, CLOSE_DELAY_MS);
                    }
                  }}
                  onClick={() => {
                    closeAll();
                    item.onSelect?.();
                  }}
                >
                  {item.icon && <NiceIcon icon={item.icon} />}
                  <span className="nice-menu-label">{item.label}</span>
                </button>
              );
            }

            return (
              <div
                key={item.id}
                className="nice-submenu-wrap"
                onPointerEnter={() => scheduleOpenSubmenu(item.id)}
                onPointerLeave={(e) => scheduleCloseSubmenu(item.id, e.clientX, e.clientY)}
              >
                <button
                  type="button"
                  role="menuitem"
                  data-menu-item="true"
                  aria-haspopup="menu"
                  disabled={item.disabled}
                  className="nice-menu-item has-submenu"
                  style={{ anchorName: subAnchor } as React.CSSProperties}
                  onClick={() => {
                    clearTimers();
                    if (openSubmenuIdRef.current === item.id) {
                      hideSubmenu(item.id);
                    } else {
                      showSubmenu(item.id);
                    }
                  }}
                  onKeyDown={(e) => {
                    if (e.key === "ArrowRight") {
                      e.preventDefault();
                      showSubmenu(item.id);
                      requestAnimationFrame(() => {
                        getDirectMenuItems(submenuRefs.current[item.id]?.querySelector(".nice-menu-list") ?? null)[0]?.focus();
                      });
                    }
                  }}
                >
                  {item.icon && <NiceIcon icon={item.icon} />}
                  <span className="nice-menu-label">{item.label}</span>
                  <NiceIcon icon={ChevronRight} className="nice-menu-chevron" />
                </button>

                <div
                  ref={(el) => {
                    submenuRefs.current[item.id] = el;
                  }}
                  id={subId}
                  popover="auto"
                  className="nice-popover-submenu"
                  style={{ positionAnchor: subAnchor } as React.CSSProperties}
                  onPointerEnter={() => {
                    clearTimers();
                    const el = submenuRefs.current[item.id];
                    if (el) delete el.dataset.bridge;
                  }}
                  onPointerLeave={() => {
                    scheduleCloseSubmenu(item.id);
                  }}
                >
                  <div
                    className="nice-menu-list"
                    role="menu"
                    {...({ focusgroup: "menu nomemory" } as Record<string, string>)}
                    onKeyDown={(e) =>
                      handleMenuKeyDown(e, submenuRefs.current[item.id]?.querySelector(".nice-menu-list") ?? null, true)
                    }
                  >
                    {item.children!.map((child) => (
                      <button
                        key={child.id}
                        type="button"
                        role="menuitem"
                        data-menu-item="true"
                        disabled={child.disabled}
                        className={child.danger ? "nice-menu-item is-danger" : "nice-menu-item"}
                        onClick={() => {
                          closeAll();
                          child.onSelect?.();
                        }}
                      >
                        {child.icon && <NiceIcon icon={child.icon} />}
                        <span className="nice-menu-label">{child.label}</span>
                      </button>
                    ))}
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      </div>
    </div>
  );
}
