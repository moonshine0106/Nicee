import type { WorkflowCandidateDto } from "../../shared/types";
import { AcceptanceChecklist } from "./AcceptanceEvidence";
import { gateFailureTitle } from "./gateFailureTitle";
import { WebResult } from "./WebResult";
import { useWebScreenshot } from "./WebScreenshot";
import { canContinue } from "../../shared/iteration";

function latestVariant(candidates: WorkflowCandidateDto[], id: string, decided: boolean) {
  const versions = candidates.filter(c => c.node_id === id)
    .sort((a, b) => b.attempt_no - a.attempt_no || b.version_no - a.version_no);
  return versions.find(v => v.status === "merged")
    ?? versions.find(v => v.status === "active" || v.status === "ready_to_merge")
    ?? (decided ? versions[0] : undefined);
}

export function comparisonVersions(candidates: WorkflowCandidateDto[]) {
  const decided = candidates.some(c => c.status === "merged");
  const a = latestVariant(candidates, "variant_a", decided);
  const b = latestVariant(candidates, "variant_b", decided);
  return { decided, a, b };
}

function resultText(c: WorkflowCandidateDto) {
  if (!c.gates_passed) return c.gate_failure ? gateFailureTitle(c.gate_failure.error_code) : "待验证";
  const review = c.reviews.at(-1);
  if (!review) return "测试通过 · 待审阅";
  if (review.status !== "valid" || review.invalidation_reason) return "测试通过 · 审阅已失效";
  return review.verdict === "approved" ? "测试和审阅通过" : "测试通过 · 审阅未通过";
}

export function VariantComparison({ versions: { decided, a, b }, mission, busy, selectedId, onSelect, showEvidence, repairFor, onContinue }: {
  versions: ReturnType<typeof comparisonVersions>;
  mission: string;
  busy: boolean;
  selectedId: string | null;
  onSelect: (id: string) => void;
  onContinue?: (candidate: WorkflowCandidateDto) => void;
  showEvidence: boolean;
  repairFor: (candidate: WorkflowCandidateDto) => ((requirement: string) => void) | undefined;
}) {
  const shotA = useWebScreenshot(mission, a, "A");
  const shotB = useWebScreenshot(mission, b, "B");
  return (
    <div className="variant-grid" aria-label="双方案对比">
      {[a, b].map((c, i) => {
        const label = i === 0 ? "方案 A" : "方案 B";
        const selected = !!c && selectedId === c.candidate_id;
        return (
          <section key={label} className="variant-card" aria-label={label} data-selected={selected}>
            <h3>{label}{decided ? c?.status === "merged" ? " · 已合并" : " · 未选用" : ""}</h3>
            {!c ? <p className="text-muted">暂无候选版本</p> : <>
              <button type="button" className={selected ? "btn-primary" : "btn-secondary"} disabled={busy} aria-pressed={selected}
                onClick={() => onSelect(c.candidate_id)}>
                {decided ? "查看" : "选择并检查"}{label}
              </button>
              {onContinue && canContinue(c) && <button type="button" className="btn-secondary" disabled={busy}
                onClick={() => onContinue(c)}>基于{label}继续修改</button>}
              <p className="text-muted">{resultText(c)} · {c.files_changed.length} 个文件 · <code>{c.candidate_head_sha.slice(0, 8)}</code></p>
              {c.web && <WebResult key={`${c.candidate_id}:${c.candidate_head_sha}`} candidate={c} mission={mission}
                shot={i === 0 ? shotA : shotB} other={i === 0 ? shotB : shotA} busy={busy} showInteractions={showEvidence} />}
              {showEvidence && <AcceptanceChecklist candidate={c} onRepair={repairFor(c)} />}
            </>}
          </section>
        );
      })}
    </div>
  );
}
