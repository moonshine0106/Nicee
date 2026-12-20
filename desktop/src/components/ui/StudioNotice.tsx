import type { ReactNode } from "react";
import { AlertCircle, FileText, Loader } from "reicon-react";
import { NiceIcon } from "./NiceIcon";

const icons = { loading: Loader, empty: FileText, error: AlertCircle };

export function StudioNotice({ kind, title, children, onRetry }: {
  kind: keyof typeof icons;
  title: string;
  children?: ReactNode;
  onRetry?: () => void;
}) {
  return (
    <div className={`studio-notice is-${kind}`} role={kind === "error" ? "alert" : "status"}>
      <NiceIcon icon={icons[kind]} />
      <div>
        <strong>{title}</strong>
        {children && <p>{children}</p>}
      </div>
      {onRetry && <button type="button" className="btn-secondary" onClick={onRetry}>重试</button>}
    </div>
  );
}
