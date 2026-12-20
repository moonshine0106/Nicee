import { ChevronRight } from "reicon-react";
import type { AcceptanceCriterionDto, VerificationStatus, WorkflowCandidateDto } from "../../shared/types";
import { NiceIcon } from "../ui/NiceIcon";
import "./acceptanceEvidence.css";

const STATUS_LABELS = { passed: "通过", failed: "未通过", unverified: "待验证" } as const;
const SOURCE_LABELS = { review: "模型审阅", plan: "任务计划", user: "用户要求", web: "浏览器实测" } as const;

function EvidenceStatus({ status, count }: { status: VerificationStatus; count?: number }) {
  return <span className="evidence-status" data-status={status}>
    {STATUS_LABELS[status]}{count === undefined ? "" : ` ${count}`}
  </span>;
}

function RevisionLabel({ candidate }: { candidate: WorkflowCandidateDto }) {
  return <span className="evidence-revision">版本 {candidate.version_no} ·{" "}
    <code title={candidate.candidate_head_sha}>{candidate.candidate_head_sha.slice(0, 8)}</code>
  </span>;
}

export function AcceptanceChecklist({ candidate, planned = [], onRepair }: {
  candidate?: WorkflowCandidateDto | null;
  planned?: string[];
  onRepair?: (requirement: string) => void;
}) {
  const items: AcceptanceCriterionDto[] = candidate ? candidate.acceptance ?? [] : planned.map((requirement, index) => ({
    id: `plan-${index}`, requirement, status: "unverified", source: "plan",
    evidence: "等待生成候选版本。", verification: "",
  }));
  if (!items.length) return null;
  const counts = { passed: 0, failed: 0, unverified: 0 };
  const active = items.filter(item => item.policy !== "retired");
  const retired = items.filter(item => item.policy === "retired");
  const regressions = active.filter(item => item.regression).length;
  for (const item of active) counts[item.status] += 1;
  return <section className="acceptance-checklist evidence-panel" aria-label="需求验收清单"
    key={candidate ? `${candidate.candidate_id}:${candidate.candidate_head_sha}` : "plan"}>
    <header className="evidence-header">
      <h3>需求验收清单</h3>
      {candidate && <RevisionLabel candidate={candidate} />}
      <div className="evidence-totals" aria-label="验收统计">
        <EvidenceStatus status="passed" count={counts.passed} />
        <EvidenceStatus status="failed" count={counts.failed} />
        <EvidenceStatus status="unverified" count={counts.unverified} />
      </div>
    </header>
    {regressions > 0 && <p className="iteration-regression" role="status">发现 {regressions} 项功能退化，上一版通过，本版未通过。</p>}
    <ul className="evidence-list">
      {active.map(item => <li key={item.id}>
        <details>
          <summary>
            <NiceIcon icon={ChevronRight} />
            <span className="evidence-label">{item.requirement}</span>
            {item.regression && <strong className="text-err">功能退化</strong>}
            {item.policy && <span className="iteration-change">{item.policy === "keep" ? "必须保留" : "允许调整"}</span>}
            <span className="evidence-source">{SOURCE_LABELS[item.source]}</span>
            <EvidenceStatus status={item.status} />
          </summary>
          <dl className="evidence-detail">
            {item.previous_status && <><dt>上一版</dt><dd>{STATUS_LABELS[item.previous_status]}</dd></>}
            <dt>证据</dt><dd>{item.evidence || "暂无记录"}</dd>
            {item.verification && <><dt>验证方式</dt><dd>{item.verification}</dd></>}
            {item.status === "failed" && onRepair && <dd className="evidence-repair">
              <button type="button" className="btn-secondary" onClick={() => onRepair(item.requirement)}>
                针对这项再修一次
              </button>
            </dd>}
          </dl>
        </details>
      </li>)}
    </ul>
    {retired.length > 0 && <details className="iteration-requirements">
      <summary>已废弃 · {retired.length} 项</summary>
      {retired.map(item => <p key={item.id} className="text-muted">{item.requirement}</p>)}
    </details>}
  </section>;
}

const actions = { input: "输入", click: "点击", key: "按键", range: "调节滑块", reload: "刷新页面", capture: "记录", assert: "检查" };
const targets: Record<string, string> = {
  "@speed": "速度", "@reset": "重置", "@reading": "阅读位置", "@chapter": "章节", "@theme": "切换主题",
  "@todoInput": "待办内容", "@todoAdd": "添加待办", "@todoItem": "待办条目", "@todoDone": "完成状态",
};

export function WebInteractionEvidence({ candidate }: { candidate: WorkflowCandidateDto }) {
  const interactions = candidate.web?.interactions;
  const steps = candidate.web?.steps;
  if (!interactions?.length && !steps?.length) return null;
  return <section className="web-interaction-evidence evidence-panel" aria-label="网页交互实测"
    key={`${candidate.candidate_id}:${candidate.candidate_head_sha}`}>
    <header className="evidence-header">
      <h3>网页交互实测</h3>
      <RevisionLabel candidate={candidate} />
    </header>
    <ul className="evidence-list">
      {steps?.length ? <li>
        <details open={steps.some(s => s.status !== "passed") || undefined}>
          <summary>
            <NiceIcon icon={ChevronRight} />
            <span className="evidence-label">操作记录 · 已执行 {steps.length} / {candidate.web?.step_count ?? steps.length} 步</span>
            <EvidenceStatus status={steps[steps.length - 1].status} />
          </summary>
          <ol className="web-step-list">
            {steps.map(s => <li key={s.index}>
              <strong>{actions[s.action]} {targets[s.target] ?? s.target}</strong>
              <EvidenceStatus status={s.status} />
              <div>预期　{s.expected}</div><div>实际　{s.actual}</div>
            </li>)}
          </ol>
        </details>
      </li> : null}
      {interactions?.map((check, index) => <li key={check.kind + index}>
        <details>
          <summary>
            <NiceIcon icon={ChevronRight} />
            <span className="evidence-label">{check.label}</span>
            <EvidenceStatus status={check.status} />
          </summary>
          <dl className="evidence-detail">
            <dt>操作</dt><dd>{check.action || "暂无记录"}</dd>
            <dt>操作前</dt><dd>{check.before || "暂无观测"}</dd>
            <dt>操作后</dt><dd>{check.after || "暂无观测"}</dd>
            <dt>结论</dt><dd>{check.detail || STATUS_LABELS[check.status]}</dd>
          </dl>
        </details>
      </li>)}
    </ul>
  </section>;
}
