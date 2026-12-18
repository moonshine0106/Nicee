import { AlertTriangle, Check, Code, FileText, FolderOpen, Layers, ShieldCheck } from "reicon-react";
import { deliveryResult, deliveryReview } from "../../shared/delivery";
import type { WorkflowCandidateDto, WorkflowNodeRunDto, WorkflowRunDetailDto } from "../../shared/types";
import { NiceIcon } from "../ui/NiceIcon";
import { SpeechText } from "./SpeechEntry";

interface Props {
  run: WorkflowRunDetailDto;
  result: ReturnType<typeof deliveryResult>;
  busy: boolean;
  onDiff: (candidate: WorkflowCandidateDto) => void;
  onFolder: () => void;
  outputs: WorkflowNodeRunDto[];
  onCompare: () => void;
  onOutput: (node: WorkflowNodeRunDto) => void;
}

function ChangedFiles({ candidate }: { candidate: WorkflowCandidateDto }) {
  const files = candidate.files_changed;
  if (!files.length) return null;
  return <div className="delivery-files">
    <h3>变更文件 <span>{files.length}</span></h3>
    <ul tabIndex={files.length > 4 ? 0 : undefined}>
      {files.map(path => {
        const split = path.lastIndexOf("/") + 1;
        return <li key={path} title={path}>
          <NiceIcon icon={FileText} />
          <span>{path.slice(split)}</span>
          <code>{path.slice(0, split)}</code>
        </li>;
      })}
    </ul>
  </div>;
}

export function DeliverySummary({ run, result, busy, onDiff, onFolder, outputs, onCompare, onOutput }: Props) {
  const { candidate, state, title } = result;
  const merged = state === "merged";
  const code = candidate && !candidate.web && run.snapshot.delivery_mode !== "competition";
  const source = candidate && run.nodes.find(n => n.node_id === candidate.node_id && n.kind === "execute" &&
    n.candidate_id === candidate.candidate_id && n.attempt_no === candidate.attempt_no &&
    n.candidate_head_sha === candidate.candidate_head_sha);
  const summary = source?.output_json.summary;
  const review = candidate && deliveryReview(candidate, run);
  const final = outputs[0];
  const answer = final?.kind === "review"
    ? final.output_json.summary || final.output_json.verdict_summary
    : final?.output_text;
  return <section className="delivery-summary" aria-label="交付成果" data-state={state}>
    <div className="delivery-main">
      <div className="delivery-title">
        <NiceIcon icon={merged ? Check : state === "pending" ? AlertTriangle : state === "output" ? FileText : Layers} />
        <h2>{title}</h2>
      </div>
      {result.note && <p className="delivery-note">{result.note}</p>}
      {candidate && <>
        <div className="delivery-meta">
          <span>版本 {candidate.version_no}</span>
          <span>{result.commit ? "合并提交" : "候选提交"} <code title={result.commit || candidate.candidate_head_sha}>
            {(result.commit || candidate.candidate_head_sha).slice(0, 8)}</code></span>
          {result.synced && <span>工作目录已同步</span>}
          {candidate.is_high_risk && <span className="text-warn">高风险</span>}
        </div>
        {typeof summary === "string" && summary.trim() && <p className="delivery-description">{summary}</p>}
        {result.warning && <p role="status" className="text-warn">{result.warning}</p>}
        <div className="delivery-checks">
          <span className={candidate.gates_passed ? "text-ok" : candidate.gate_failure ? "text-err" : ""}>
            <NiceIcon icon={candidate.gates_passed ? Check : Code} />
            {candidate.gates_passed ? "测试通过" : candidate.gate_failure ? "测试未通过"
              : candidate.gates_configured ? "测试待验证" : "未配置测试"}
          </span>
          <span className={review === "审阅通过" ? "text-ok" : ""}><NiceIcon icon={ShieldCheck} />{review}</span>
          {candidate.same_provider_review && <span>同供应商审阅</span>}
          {candidate.diff_truncated && <span className="text-warn">审阅差异已截断</span>}
        </div>
        <div className="delivery-actions">
          {code && merged && <button type="button" className="btn-primary" onClick={onFolder}>
            <NiceIcon icon={FolderOpen} />打开工作目录
          </button>}
          <button type="button" className={code && !merged ? "btn-primary" : "btn-secondary"}
            disabled={busy} onClick={() => onDiff(candidate)}>
            <NiceIcon icon={Code} />查看变更 · {candidate.files_changed.length} 个文件
          </button>
        </div>
      </>}
      {state === "output" && (outputs.length > 1
        ? <button type="button" className="btn-secondary" onClick={onCompare}>并列查看 {outputs.length} 份输出</button>
        : final && ((typeof answer === "string" && answer.trim()) || final.output_truncated)
          ? <>
            {typeof answer === "string" && answer.trim() &&
              <div className="delivery-answer"><SpeechText text={answer} /></div>}
            {final.output_truncated && <button type="button" className="btn-inline-link" onClick={() => onOutput(final)}>
              在节点中查看完整输出</button>}
          </>
          : <p className="delivery-note">没有可预览的最终正文，可在下方查看各节点的运行记录。</p>)}
    </div>
    {code && <ChangedFiles candidate={candidate} />}
  </section>;
}
