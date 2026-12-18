import { type ReactNode, type RefObject, useEffect, useRef } from "react";

interface ModalDialogProps {
  open: boolean;
  className?: string;
  labelledBy?: string;
  describedBy?: string;
  preventEscape?: boolean;
  initialFocusRef?: RefObject<HTMLElement | null>;
  onCancelAttempt?: () => void;
  onResolve?: (returnValue: string) => void;
  children: ReactNode;
}

/**
 * Native <dialog> primitive obeying modern-web-guidance/dialog:
 * - Strictly driven via showModal() / close()
 * - No redundant role="dialog", aria-modal, or manual focus trap
 * - Resets dialog.returnValue immediately on open and close
 */
export function ModalDialog({
  open,
  className,
  labelledBy,
  describedBy,
  preventEscape = false,
  initialFocusRef,
  onCancelAttempt,
  onResolve,
  children,
}: ModalDialogProps) {
  const dialogRef = useRef<HTMLDialogElement | null>(null);

  useEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg) return;

    if (open) {
      if (!dlg.open) {
        dlg.returnValue = "";
        dlg.showModal();
        initialFocusRef?.current?.focus();
      }
    } else if (dlg.open) {
      dlg.returnValue = "";
      dlg.close();
    }
  }, [open, initialFocusRef]);

  return (
    <dialog
      ref={dialogRef}
      className={className ? `nice-modal-dialog ${className}` : "nice-modal-dialog"}
      aria-labelledby={labelledBy}
      aria-describedby={describedBy}
      onCancel={(e) => {
        if (preventEscape) {
          e.preventDefault();
          onCancelAttempt?.();
          initialFocusRef?.current?.focus();
        }
      }}
      onClose={() => {
        const dlg = dialogRef.current;
        // Native close is queued. A newer showModal() may have reopened the same element.
        if (!dlg || dlg.open) return;
        const chosen = dlg.returnValue;
        dlg.returnValue = "";
        onResolve?.(chosen);
      }}
      {...(preventEscape ? ({ closedby: "none" } as Record<string, string>) : {})}
    >
      {children}
    </dialog>
  );
}
