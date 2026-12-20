import { type ComponentType, type KeyboardEvent, useId, useRef } from "react";
import { NiceIcon, type ReiconComponentProps } from "./NiceIcon";

export interface PopupMenuItem {
  id: string;
  label: string;
  icon?: ComponentType<ReiconComponentProps>;
  disabled?: boolean;
  danger?: boolean;
  onSelect?: () => void;
}

interface PopupMenuProps {
  triggerLabel: string;
  triggerAriaLabel?: string;
  triggerIcon?: ComponentType<ReiconComponentProps>;
  triggerClassName?: string;
  items: PopupMenuItem[];
  align?: "start" | "end";
}

function getDirectMenuItems(container: HTMLElement | null): HTMLButtonElement[] {
  if (!container) return [];
  return Array.from(container.querySelectorAll<HTMLButtonElement>(":scope > [data-menu-item='true']:not(:disabled)"));
}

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
  const closeMenu = () => {
    const root = rootPopoverRef.current;
    if (root?.matches(":popover-open")) root.hidePopover();
    triggerRef.current?.focus();
  };

  const handleMenuKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key === "Escape") {
      e.preventDefault();
      closeMenu();
      return;
    }
    const menuItems = getDirectMenuItems(e.currentTarget);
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

  return (
    <div className="popup-menu-root">
      <button
        ref={triggerRef}
        type="button"
        className={triggerClassName ?? "btn-ghost"}
        style={{ anchorName } as React.CSSProperties}
        aria-haspopup="menu"
        aria-label={triggerAriaLabel}
        popoverTarget={menuId}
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
            getDirectMenuItems(rootListRef.current)[0]?.focus();
          }
        }}
      >
        <div
          ref={rootListRef}
          className="nice-menu-list"
          role="menu"
          onKeyDown={handleMenuKeyDown}
        >
          {items.map(item => (
            <button
              key={item.id}
              type="button"
              role="menuitem"
              data-menu-item="true"
              disabled={item.disabled}
              className={item.danger ? "nice-menu-item is-danger" : "nice-menu-item"}
              onClick={() => {
                closeMenu();
                item.onSelect?.();
              }}
            >
              {item.icon && <NiceIcon icon={item.icon} />}
              <span className="nice-menu-label">{item.label}</span>
            </button>
          ))}
        </div>
      </div>
    </div>
  );
}
