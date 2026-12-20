import type { ComponentType } from "react";

export interface ReiconComponentProps {
  size?: number | string;
  weight?: "Filled" | "Outline";
  strokeWidth?: number | string;
  color?: string;
  className?: string;
}

interface NiceIconProps {
  icon: ComponentType<ReiconComponentProps>;
  className?: string;
  color?: string;
}

/**
 * Unified Reicon wrapper obeying DESIGN.md §3:
 * 18px icon body with 1.5px outline stroke centered in a 24x24 transparent box.
 */
export function NiceIcon({ icon: Icon, className, color = "currentColor" }: NiceIconProps) {
  return (
    <span className={className ? `nice-icon ${className}` : "nice-icon"} aria-hidden="true">
      <Icon size={18} strokeWidth={1.5} weight="Outline" color={color} />
    </span>
  );
}
