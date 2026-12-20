import { useEffect, useRef, useState } from "react";
import type { IterationChoice, IterationPreview, MissionSummaryDto, RetentionPolicy, WorkflowCandidateDto,
  WorkflowRunDetailDto } from "../../shared/types";
import { canContinue, versionName } from "../../shared/iteration";
import "./iteration.css";

const resultNames = { passed: "上次通过", failed: "上次未通过", unverified: "上次待验证" };
const policyNames = { keep: "必须保留", flexible: "允许调整", retired: "已废弃" };
const recommendationNames = { keep: "沿用", replace: "替换", retire: "废弃" };
const deliveryLabels: Record<string, string> = {
  auto_merge: "手动确认合并", candidate: "只保留候选", confirm: "手动确认合并", competition: "手动选版合并",
};

export function IterationPanel({ summary, run, source, onSource, wish, setWish, submit, busy, error, inputRef }: {
  summary: MissionSummaryDto;
  run: WorkflowRunDetailDto;
  source: WorkflowCandidateDto | null;
  onSource: (candidate: WorkflowCandidateDto | null) => void;
  wish: string;
  setWish: (text: string) => void;
  submit: (choice: IterationChoice) => void;
  busy: boolean;
  error: string;
  inputRef: React.RefObject<HTMLInputElement | null>;
}) {
  const [selection, setSelection] = useState<{ scope: string; policies: Record<string, RetentionPolicy> }>({
    scope: "", policies: {},
  });
  const [route, setRoute] = useState("auto");
  const [revision, setRevision] = useState(0);
  const [state, setState] = useState<{ key: string; scope: string; preview?: IterationPreview; error?: string }>({
    key: "", scope: "",
  });
  const stamp = useRef(0);
  const text = wish.trim();
  const candidates = run.candidates?.filter(canContinue) ?? [];
  const available = !source || candidates.some(c => c.candidate_id === source.candidate_id &&
    c.candidate_head_sha === source.candidate_head_sha);
  const ref = source ? { candidate_id: source.candidate_id, candidate_head_sha: source.candidate_head_sha } : null;
  const { mission_handle: handle, owner_generation: generation } = summary;
  const scope = JSON.stringify([handle, generation, run.snapshot_sha256, ref]);
  const policies = selection.scope === scope ? selection.policies : {};
  const payload = JSON.stringify({ source: ref, policies });
  const inputScope = JSON.stringify([scope, text, revision, available]);
  const key = JSON.stringify([inputScope, payload]);
  useEffect(() => {
    const id = ++stamp.current;
    if (!text || !available) return;
    const timer = setTimeout(async () => {
      try {
        const res = await window.niceDesktop.previewIteration(handle, generation, text, JSON.parse(payload));
        if (stamp.current === id) setState(res.ok && res.preview ? { key, scope: inputScope, preview: res.preview } :
          { key, scope: inputScope, error: res.error?.message || "未能预览续改流程。" });
      } catch {
        if (stamp.current === id) setState({key, scope: inputScope, error: "未能连接工作区，请稍后重试。"});
      }
    }, 275);
    return () => { clearTimeout(timer); ++stamp.current; };
  }, [key, inputScope, handle, generation, text, payload, available]);

  const preview = state.key === key ? state.preview : undefined;
  const failure = !available ? "所选版本已变化，请重新选择起点。" : state.key === key ? state.error : "";
  const options = preview?.options ?? [];
  const picked = options.find(o => o.id === (route === "auto" ? preview?.recommended : route));
  const items = state.scope === inputScope ? state.preview?.requirements ?? [] : [];
  const chosenPolicy = (item: IterationPreview["requirements"][number]) =>
    policies[item.id] ?? item.recommendation?.policy ?? item.policy;
  const frozen = items.filter(item => chosenPolicy(item) === "keep").length;
  const replacements = items.filter(item => item.recommendation?.kind === "replace" &&
    chosenPolicy(item) === "flexible").length;
  const setPolicy = (id: string, value: string) => {
    const next = { ...policies };
    if (value) next[id] = value as RetentionPolicy;
    else delete next[id];
    setSelection({ scope, policies: next });
  };
  const start = () => {
    if (busy || !text || !preview || !picked) return;
    submit({ source: ref, policies, route, token: preview.token });
  };
  return <form className="wish-form iteration-form" aria-label="继续修改" onSubmit={e => { e.preventDefault(); start(); }}>
    <div className="iteration-head">
      <strong>继续修改</strong>
      <label>起点
        <select className="nice-select" aria-label="续改起点" disabled={busy} value={source?.candidate_id ?? ""}
          onChange={e => onSource(candidates.find(c => c.candidate_id === e.target.value) ?? null)}>
          {run.status === "completed" && <option value="">{run.target_branch} · 最新提交</option>}
          {!available && source && <option value={source.candidate_id}>所选版本已失效</option>}
          {[...candidates].reverse().map(c => <option value={c.candidate_id} key={c.candidate_id}>
            {versionName(c)} · {c.candidate_head_sha.slice(0,8)}{c.status === "superseded" ? " · 历史" : ""}
          </option>)}
        </select>
      </label>
      <span className="text-muted">{source ? "保留原版本，在新任务里修改" : "从目标分支新建任务"}</span>
    </div>
    {!source && candidates.length > 0 && <span className="text-muted">
      当前起点不含未合并的改动。要接着某一版做，请在「起点」中选它。
      {candidates.some(c => c.status === "ready_to_merge") && ["competition", "confirm"].includes(run.snapshot.delivery_mode ?? "")
        && "从目标分支继续会排队等待上一次合并。"}
    </span>}
    <div className="wish-line">
      <input className="nice-input" ref={inputRef} aria-label="修改要求" maxLength={2000}
        placeholder="还想改哪里？例如，把标题字号调大一点" value={wish} disabled={busy}
        onChange={e => setWish(e.target.value)} />
      <button type="submit" className="btn-primary" disabled={busy || !picked}>
        {busy ? "正在处理…" : source ? "开始续改" : "继续许愿"}
      </button>
    </div>
    {preview && <div className="iteration-plan">
      <label>流程
        <select className="nice-select" aria-label="续改流程" disabled={busy} value={route}
          onChange={e => setRoute(e.target.value)}>
          <option value="auto">推荐 · {options.find(o => o.id === preview.recommended)?.label}</option>
          {!picked && <option disabled value={route}>原选择不再适用</option>}
          {options.map(o => <option key={o.id} value={o.id}>{o.label} · {o.calls} 次</option>)}
        </select>
      </label>
      {picked && <><strong>预计 {picked.calls} 次调用</strong>
        <span className="text-muted">{deliveryLabels[picked.delivery_mode ?? ""]}</span></>}
      <p className="text-muted">{picked ? (route === "auto" ? preview.reason : picked.description) +
        " 不含重试与返工。" : "修改要求已变化，请重新选择流程。"}</p>
    </div>}
    {text && !preview && !failure && <span className="text-muted" role="status">正在本地核对版本和流程…</span>}
    {!text && <span className="text-muted">输入修改要求后，可调整流程和历史需求。预览不会调用模型。</span>}
    {preview?.new_requirements && <div className="iteration-new-requirements">
      <strong>本轮新增和修改 · {preview.new_requirements.length} 项</strong>
      {preview.new_requirements.length > 0 && <ul>
        {preview.new_requirements.map(item => <li key={item.requirement}>
          {item.requirement}
          {item.reason !== "来自本次修改要求。" && <small>{item.reason}</small>}
        </li>)}
      </ul>}
    </div>}
    {items.length > 0 && <details className="iteration-requirements"
      open={items.some(item => item.recommendation?.kind === "replace") || undefined}>
      <summary>历史需求 · {items.length} 项<span>必须保留 {frozen} 项</span>
        {replacements > 0 && <span>建议替换 {replacements} 项</span>}
      </summary>
      <p className="text-muted">必须保留的要求会重新验收。你选择的保留方式优先。</p>
      {items.map(item => <label key={item.id}>
        <span>{item.requirement}
          {item.recommendation && <small className="iteration-recommendation">
            {recommendationNames[item.recommendation.kind]} · {item.recommendation.reason}
          </small>}
        </span>
        <small>{resultNames[item.previous_status]}</small>
        <select className="nice-select" aria-label={"保留方式 · " + item.requirement}
          value={policies[item.id] ?? ""} disabled={busy}
          onChange={e => setPolicy(item.id, e.target.value)}>
          <option value="">跟随建议 · {policyNames[item.recommendation?.policy ?? item.policy]}</option>
          <option value="keep">必须保留</option><option value="flexible">允许调整</option>
          <option value="retired">已废弃</option>
        </select>
      </label>)}
    </details>}
    {(failure || error) && <div role="alert" className="text-err">{failure || error}{" "}
      {available && <button className="btn-inline-link" type="button" disabled={busy}
        onClick={() => { setRevision(n => n + 1); setWish(wish); }}>刷新预览</button>}
    </div>}
    {run.status !== "completed" && <button type="button" className="btn-inline-link iteration-cancel" disabled={busy}
      onClick={() => onSource(null)}>取消续改</button>}
  </form>;
}
