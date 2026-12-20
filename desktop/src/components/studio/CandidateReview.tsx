import { useEffect, useState } from "react";
import type { ModelCatalogEntry, WorkflowCandidateDto, WorkflowNodeDto } from "../../shared/types";
import type { useWorkflowActions } from "./useWorkflowActions";

type Actions = ReturnType<typeof useWorkflowActions>;
const key = (m: ModelCatalogEntry) => `${m.provider}:${m.native_model}`;

export function useReviewer(candidate: WorkflowCandidateDto | null, catalog: ModelCatalogEntry[], nodes: WorkflowNodeDto[]) {
  const [choice, setChoice] = useState("");
  const eligible = catalog.filter(m => m.available && candidate?.eligible_reviewer_providers.includes(m.provider));
  const configured = nodes.find(n => n.kind === "review" && n.review_target === "candidate_diff")?.model;
  const independent = (m: ModelCatalogEntry) => !candidate?.contributing_providers.includes(m.provider);
  const selected = eligible.find(m => key(m) === choice)
    ?? eligible.find(m => m.provider === configured?.provider && m.native_model === configured.native_model)
    ?? eligible.find(m => m.provider === "codex" && independent(m))
    ?? eligible.find(independent)
    ?? eligible.find(m => m.provider === "codex")
    ?? eligible[0];
  const value = selected ? key(selected) : "";
  useEffect(() => { if (value) setChoice(value); }, [value]);
  return { eligible, selected, value, setChoice };
}

export function CandidateReview({ candidate, reviewer, open, busy, pending, onReview, onRebase }: {
  candidate: WorkflowCandidateDto;
  reviewer: ReturnType<typeof useReviewer>;
  open: boolean;
  busy: boolean;
  pending: Actions["localBusy"];
  onReview: Actions["reviewCandidate"];
  onRebase: Actions["handleRebaseCandidate"];
}) {
  const id = candidate.candidate_id;
  return <details className="wf-candidate-more wf-review-details" open={open}>
    <summary>手动审阅与变基</summary>
    {!reviewer.eligible.length && <p className="wf-field-hint">暂无可选审阅模型，可在「模型与供应商」中重新扫描。</p>}
    <div className="wf-action-buttons">
      <select aria-label="选择审阅模型" className="nice-select wf-review-select"
        value={reviewer.value} onChange={e => reviewer.setChoice(e.target.value)}>
        {reviewer.eligible.map(m => <option key={key(m)} value={key(m)}>{m.provider} / {m.native_model}</option>)}
      </select>
      <button type="button" className="btn-secondary" disabled={busy || !candidate.gates_passed || !reviewer.selected}
        onClick={() => void onReview(candidate, reviewer.selected)}>
        {pending === `rev_${id}` ? "审阅中…" : "执行审阅"}
      </button>
      <button type="button" className="btn-secondary" disabled={busy}
        onClick={() => void onRebase(id)}>
        {pending === `rebase_${id}` ? "正在 Rebase…" : "更新基线 (Rebase)"}
      </button>
    </div>
  </details>;
}
