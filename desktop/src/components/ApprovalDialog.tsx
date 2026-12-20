import { useEffect, useId, useRef, useState } from "react";
import type { ApprovalPromptDto } from "../shared/types";
import type { PendingAuthDialogState } from "../state/missionState";
import { ShieldAlert } from "reicon-react";
import { NiceIcon } from "./ui/NiceIcon";
import { ModalDialog } from "./ui/ModalDialog";

interface ApprovalDialogProps {
  pending: NonNullable<PendingAuthDialogState>;
  error?: string;
  busy: boolean;
  onApproveTool: (approval: ApprovalPromptDto) => void;
  onDenyTool: (approval: ApprovalPromptDto) => void;
}

export function ApprovalDialog({
  pending,
  error,
  busy,
  onApproveTool,
  onDenyTool,
}: ApprovalDialogProps) {
  const safeBtnRef = useRef<HTMLButtonElement | null>(null);
  const headingId = useId();
  const guardHintId = useId();
  const [cancelHintVisible, setCancelHintVisible] = useState(false);

  useEffect(() => {
    if (!busy) safeBtnRef.current?.focus();
  }, [busy]);

  return (
    <ModalDialog
      open
      className="auth-dialog"
      labelledBy={headingId}
      describedBy={cancelHintVisible ? guardHintId : undefined}
      preventEscape
      initialFocusRef={safeBtnRef}
      onCancelAttempt={() => setCancelHintVisible(true)}
    >
      {pending && (
        <div className="auth-dialog-body">
          <h1 id={headingId} className="auth-dialog-title">
            <NiceIcon icon={ShieldAlert} />高危操作授权
          </h1>

          <div className="approval-operation">
            <strong>{pending.approval.operation_summary}</strong>
            <span>{pending.approval.operation_kind} · {pending.approval.risk_level}</span>
          </div>
          <dl className="auth-kv-list">
            <div className="auth-kv-row">
              <dt>任务 / 世代</dt>
              <dd className="mono">
                {pending.approval.mission_id} · gen={pending.approval.owner_generation}
              </dd>
            </div>
            <div className="auth-kv-row">
              <dt>{pending.approval.node_id ? "节点 / 模型" : "阶段 / 模型"}</dt>
              <dd className="mono">
                {pending.approval.node_id
                  ? `${pending.approval.node_title || pending.approval.node_id} [${pending.approval.node_id}]`
                  : pending.approval.stage_id}{" "}
                · {pending.approval.provider}/{pending.approval.native_model}
              </dd>
            </div>
            <div className="auth-kv-row">
              <dt>SHA-256</dt>
              <dd className="mono">{pending.approval.operation_summary_sha256}</dd>
            </div>
            {pending.approval.command_preview && (
              <div className="auth-kv-row">
                <dt>命令预览</dt>
                <dd className="mono approval-command">{pending.approval.command_preview}</dd>
              </div>
            )}
            {pending.approval.target_paths && pending.approval.target_paths.length > 0 && (
              <div className="auth-kv-row">
                <dt>受影响路径</dt>
                <dd className="mono">{pending.approval.target_paths.join(", ")}</dd>
              </div>
            )}
          </dl>

          <p
            id={guardHintId}
            className="auth-guard-hint"
            style={{ visibility: cancelHintVisible ? "visible" : "hidden" }}
          >
            请明确选择拒绝或确认。
          </p>

          {error && <p role="alert">{error}</p>}
          <div className="auth-dialog-actions">
            <button
              ref={safeBtnRef}
              type="button"
              value="deny"
              onClick={() => onDenyTool(pending.approval)}
              autoFocus
              disabled={busy}
              className="btn-secondary"
            >
              拒绝
            </button>
            <button
              type="button"
              value="confirm"
              onClick={() => onApproveTool(pending.approval)}
              disabled={busy}
              className="btn-primary-pill"
            >
              确认并调用原生授权
            </button>
          </div>
        </div>
      )}
    </ModalDialog>
  );
}
